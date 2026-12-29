#!/usr/bin/env python3
"""zapret-observer -- Nix delivery adapter (Observer v1).

Contract (delivery adapter, see contrib/nix/README.md and TASK.md section 4):

    discover() -> CandidateRef
    retain(ref)
    prepare(ref) -> LaunchRef
    select(ref, expectedActive)
    restore(previous)
    release(ref)

The adapter delivers Observer *candidates* that arrive as immutable Nix store
paths (a closure with its dependencies).  It keeps them alive with GC roots,
stages a launcher-visible view, and switches the Observer's **dedicated Nix
profile** between generations.  It NEVER touches the system profile
(/nix/var/nix/profiles/system), never runs nixos-rebuild, and never writes
/var/lib/zapret/{current,previous,state,generations} -- those belong to the
observer and the zapret generations.

Two ways to use it:

  1. CLI (shell wrappers / launcher / nix profile generation hook):
       adapter.py [--json] <command> ...
     Exit codes follow Observer v1: 0 success, 2 bad request, 3 busy,
     4 policy refusal, 5 insufficient data, 6 candidate rejected / rolled back,
     7 recovery failed.
  2. In-process Python object implementing the observer core DeliveryAdapter
     protocol (observer/core/adapter.py):
       from adapter import NixAdapter
       adapter = NixAdapter()               # name == "nix"
       ref = adapter.discover()             # CandidateRef | None
       launch = adapter.prepare(ref)        # LaunchRef(path=staged store path)
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Iterable

API_VERSION = 1
ADAPTER_NAME = "nix"
PROFILE_KIND = "observer"

EXIT_OK = 0
EXIT_BAD_REQUEST = 2
EXIT_BUSY = 3
EXIT_POLICY = 4
EXIT_NO_DATA = 5
EXIT_REJECTED = 6
EXIT_RECOVERY = 7

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")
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


def _diag(message: str) -> None:
    sys.stderr.write("zapret-observer-nix: " + message + "\n")


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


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
        "store_path",
    )

    def __init__(self, **kwargs: Any):
        for name in self.FIELDS:
            setattr(self, name, kwargs.get(name, ""))
        digest = kwargs.get("digest")
        if digest is not None:
            self.hash = digest
        protocol = kwargs.get("protocol")
        if protocol is not None:
            self.proto = str(protocol)
        self.path = kwargs.get("path")
        self.slot = kwargs.get("slot")

    def __getattr__(self, name: str) -> Any:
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
        data = {
            "id": self.id,
            "source": self.source,
            "version": self.version,
            "digest": self.hash,
            "protocol": int(self.proto or API_VERSION),
            "path": self.path,
            "slot": self.slot,
        }
        if self.store_path:
            data["store_path"] = self.store_path
        return data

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
            store_path=getattr(obj, "store_path", ""),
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


def _valid_id(value: str) -> bool:
    return bool(value) and bool(_ID_RE.match(value)) and ".." not in value and "/" not in value


def _valid_date(value: str) -> bool:
    if not _DATE_RE.match(value):
        return False
    try:
        time.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return False
    return True


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _store_path_digest(store_path: str) -> str:
    """sha256 of the Nix store path string (stable identity of a closure)."""
    return _sha256_bytes(store_path.encode("utf-8"))


# ---------------------------------------------------------------------------
# Filesystem helpers
# ---------------------------------------------------------------------------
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


def _atomic_symlink(target: str, link: Path) -> None:
    """Atomically point *link* at *target* (same-filesystem rename)."""
    link.parent.mkdir(parents=True, exist_ok=True)
    tmp = link.parent / (".tmp." + link.name + "." + str(os.getpid()) + "." + str(time.time_ns()))
    try:
        os.symlink(target, tmp)
        os.replace(tmp, link)
    except BaseException:
        try:
            os.unlink(tmp)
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


def _safe_store_path(path: str, store_root: str = "/nix/store") -> bool:
    """A Nix store path: <store_root>/<32 chars>-<name>, no traversal."""
    prefix = store_root.rstrip("/") + "/"
    if not path or not path.startswith(prefix):
        return False
    if ".." in path or "//" in path:
        return False
    tail = path[len(prefix):]
    if "/" in tail or not tail:
        return False
    return bool(re.match(r"^[0-9a-df-np-sv-z]{32}-[A-Za-z0-9+._?=-]+$", tail))


def _sibling_binary(primary: str, name: str) -> str | None:
    """Return <dir of primary>/<name> when primary is an absolute path and the
    sibling exists and is executable; otherwise None.

    On a NixOS host the nix, nix-env and nix-store binaries live in the same
    store path's bin/.  When ZAPRET_OBSERVER_NIX_BIN points at a fake binary
    (tests) the fake directory may provide nix-env/nix-store siblings too.
    """
    if not primary or os.sep not in primary:
        return None
    candidate = os.path.join(os.path.dirname(os.path.abspath(primary)), name)
    if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
        return candidate
    return None


# ---------------------------------------------------------------------------
# Paths / configuration (sandboxable through environment variables)
# ---------------------------------------------------------------------------
class Paths:
    """Adapter-owned locations; all overridable for tests and NixOS module."""

    def __init__(self) -> None:
        # Do NOT resolve() the profile: it is a symlink to a generation link,
        # and resolving it would move the profile identity onto the store path.
        self.state = Path(
            os.environ.get("ZAPRET_OBSERVER_NIX_STATE")
            or os.path.join(os.environ.get("ZAPRET_OBSERVER_STATE_DIR", "/var/lib/zapret-observer"), "nix")
        ).absolute()
        # Dedicated Nix profile for the Observer (never the system profile).
        self.profile = Path(os.environ.get("ZAPRET_OBSERVER_NIX_PROFILE") or (self.state / "profile")).absolute()
        self.candidates = Path(
            os.environ.get("ZAPRET_OBSERVER_NIX_CANDIDATES") or (self.state / "candidates")
        ).absolute()
        self.staging = Path(os.environ.get("ZAPRET_OBSERVER_NIX_STAGING") or (self.state / "staging")).absolute()
        self.gc_roots = Path(os.environ.get("ZAPRET_OBSERVER_NIX_GC_ROOTS") or (self.state / "gc-roots")).absolute()
        self.claims = self.state / "claims"
        self.locks = self.state / "locks"
        self.notifications = self.state / "notifications"
        self.lock_timeout = float(os.environ.get("ZAPRET_OBSERVER_NIX_LOCK_TIMEOUT", "10"))
        # Nix binary; a fake is allowed in tests (no real nix store needed).
        self.nix = os.environ.get("ZAPRET_OBSERVER_NIX_BIN", "nix")
        # Companion Nix CLIs.  The adapter needs the classic nix-env/nix-store
        # tools: nix-env --set creates a generation per candidate and registers
        # its profile-N-link as a real GC root; nix-store --add-root registers an
        # indirect GC root (nix 2.24 has no `nix store add-root` subcommand).
        self.nix_env = os.environ.get("ZAPRET_OBSERVER_NIX_ENV_BIN") or _sibling_binary(self.nix, "nix-env") or "nix-env"
        self.nix_store = os.environ.get("ZAPRET_OBSERVER_NIX_STORE_BIN") or _sibling_binary(self.nix, "nix-store") or "nix-store"
        # Store prefix: /nix/store on real systems; overridable for sandboxes.
        self.store_root = os.environ.get("ZAPRET_OBSERVER_NIX_STORE_ROOT", "/nix/store").rstrip("/")
        # System profile guard: these profiles must never be switched by us.
        self.forbidden_profiles = (
            "/nix/var/nix/profiles/system",
            "/nix/var/nix/profiles/default",
        )

    def guard(self) -> None:
        prof = str(self.profile)
        for bad in self.forbidden_profiles:
            if prof == bad or prof.startswith(bad + "/") or prof.startswith(bad + "-"):
                raise AdapterError(
                    EXIT_POLICY,
                    f"refusing to manage system profile {bad!r}; only the dedicated observer profile may switch",
                    reason="system_profile_forbidden",
                )
        if prof.startswith("/nix/store/"):
            raise AdapterError(EXIT_POLICY, "observer profile must not live in the nix store", reason="store_profile_forbidden")


class Lock:
    """flock-based advisory lock; raises AdapterError(EXIT_BUSY) on timeout."""

    def __init__(self, path: Path, timeout: float):
        self.path = path
        self.timeout = timeout
        self._fd: int | None = None

    def __enter__(self) -> "Lock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fd = os.open(str(self.path), os.O_RDWR | os.O_CREAT, 0o600)
        deadline = time.time() + self.timeout
        while True:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except BlockingIOError:
                if time.time() >= deadline:
                    os.close(self._fd)
                    self._fd = None
                    raise AdapterError(EXIT_BUSY, f"lock busy: {self.path.name}", reason="busy")
                time.sleep(0.05)

    def __exit__(self, *exc: Any) -> None:
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
                self._fd = None


# ---------------------------------------------------------------------------
# Nix profile generation management
# ---------------------------------------------------------------------------
class NixProfile:
    """A dedicated Nix profile managed with the classic nix-env profile model.

    Generations live in <dir>/<name>-<n>-link, the current generation is
    <dir>/<name> (a relative symlink to <name>-<n>-link).  Switching uses
    `nix-env --profile <profile> --set <store_path>`, which creates a new
    generation per candidate AND registers the generation link as a real
    GC root (unlike `nix profile install`, which does not create a new
    generation when the package name is unchanged and rejects --no-connect).
    """

    def __init__(self, profile: Path, nix_env: str = "nix-env", store_root: str = "/nix/store"):
        self.profile = profile
        self.nix_env = nix_env
        self.store_root = store_root.rstrip("/")
        self.name = profile.name
        self.parent = profile.parent

    # -- generation enumeration -----------------------------------------
    def generation_links(self) -> list[tuple[int, Path]]:
        links: list[tuple[int, Path]] = []
        if not self.parent.is_dir():
            return links
        pattern = re.compile(r"^" + re.escape(self.name) + r"-(\d+)-link$")
        for child in self.parent.iterdir():
            m = pattern.match(child.name)
            if m:
                links.append((int(m.group(1)), child))
        links.sort(key=lambda item: item[0])
        return links

    def meta_path(self, generation: int) -> Path:
        """Sidecar metadata for a generation.

        Kept OUTSIDE the profile directory: nix-env scans profile-* entries
        there and would try to treat e.g. profile-1-link.meta as a profile
        link (read_symlink error).  Lives under <state>/generations/.
        """
        return self.parent / "generations" / f"{self.name}-{generation}.meta"

    def read_meta(self, generation: int) -> dict[str, str]:
        return _read_kv(self.meta_path(generation))

    def write_meta(self, generation: int, pairs: dict[str, str]) -> None:
        self.meta_path(generation).parent.mkdir(parents=True, exist_ok=True)
        _write_kv(self.meta_path(generation), pairs)

    def _profile_link_target(self) -> Path | None:
        """Path the profile symlink points at, or None if not a symlink.

        nix-env style profiles are symlinks to <name>-<n>-link; if a profile
        is a directory (broken legacy layout) it is reported as no generation.
        """
        try:
            target = os.readlink(self.profile)
        except OSError:
            return None
        target_path = Path(target)
        if not target_path.is_absolute():
            target_path = self.profile.parent / target_path
        return target_path

    def current_generation(self) -> int:
        target_path = self._profile_link_target()
        if target_path is None:
            return 0
        m = re.match(r"^" + re.escape(self.name) + r"-(\d+)-link$", target_path.name)
        return int(m.group(1)) if m else 0

    def generations(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for num, link in self.generation_links():
            rows.append(
                {
                    "generation": num,
                    "link": str(link),
                    "path": os.path.realpath(link),
                    "active": num == self.current_generation(),
                    "meta": self.read_meta(num),
                }
            )
        return rows

    def active_store_path(self) -> str:
        target_path = self._profile_link_target()
        if target_path is None:
            return ""
        return os.path.realpath(target_path)

    # -- mutation -------------------------------------------------------
    def _run_nix_env(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                [self.nix_env, *args],
                capture_output=True,
                text=True,
                timeout=600,
                check=False,
            )
        except FileNotFoundError:
            raise AdapterError(
                EXIT_POLICY,
                f"nix-env binary not found: {self.nix_env!r} (nix-env is required to create profile generations)",
                reason="nix_env_missing",
            )
        except subprocess.TimeoutExpired:
            raise AdapterError(EXIT_RECOVERY, "nix-env operation timed out", reason="nix_timeout")

    def switch_to_store_path(self, store_path: str) -> int:
        """Set *store_path* as a new generation of this dedicated profile.

        Uses `nix-env --profile <profile> --set <store_path>`: one generation
        per candidate store path and a real GC root for every generation link.
        """
        if not _safe_store_path(store_path, self.store_root):
            raise AdapterError(EXIT_BAD_REQUEST, f"not a nix store path: {store_path!r}", reason="bad_store_path")
        if not os.path.exists(store_path):
            raise AdapterError(EXIT_NO_DATA, f"store path not present: {store_path}", reason="store_path_missing")
        # The profile path must be absent or a symlink (tolerant of an empty
        # leftover directory); a non-empty directory is a different profile and
        # must never be replaced.
        if self.profile.exists() and not self.profile.is_symlink():
            if self.profile.is_dir() and not any(self.profile.iterdir()) and not self.generation_links():
                self.profile.rmdir()
            else:
                raise AdapterError(
                    EXIT_POLICY,
                    f"profile path is not a symlink: {self.profile}",
                    reason="profile_not_symlink",
                )
        before = self.current_generation()
        proc = self._run_nix_env(["--profile", str(self.profile), "--set", store_path])
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            message = detail[-1] if detail else f"nix-env --set failed ({proc.returncode})"
            raise AdapterError(EXIT_POLICY, message, reason="nix_profile_set_failed")
        gen = self.current_generation()
        if gen <= 0 or gen == before or not self.profile.is_symlink():
            raise AdapterError(
                EXIT_RECOVERY,
                f"nix-env --set did not create a new profile generation (before={before}, after={gen})",
                reason="no_generation",
            )
        if self.active_store_path() != store_path:
            raise AdapterError(
                EXIT_RECOVERY,
                f"profile generation {gen} does not point at {store_path} (it points at {self.active_store_path()})",
                reason="generation_mismatch",
            )
        self.write_meta(
            gen,
            {
                "store_path": store_path,
                "switched_at": _now(),
                "generation": str(gen),
                "kind": PROFILE_KIND,
            },
        )
        return gen

    def rollback_to(self, generation: int) -> None:
        """Point the dedicated profile back at an existing generation.

        Uses `nix-env --profile <profile> --switch-generation N` when the
        binary is available (this is the official profile operation and keeps
        the `profile -> profile-N-link` relative symlink layout), falling back
        to the equivalent atomic local symlink swap.  It never touches the
        system profile and never runs nixos-rebuild.
        """
        if generation <= 0:
            raise AdapterError(EXIT_BAD_REQUEST, f"bad generation: {generation}", reason="bad_generation")
        link = self.parent / f"{self.name}-{generation}-link"
        if not link.is_symlink():
            raise AdapterError(EXIT_RECOVERY, f"generation {generation} is missing", reason="generation_missing")
        target = os.path.realpath(link)
        if not target or not os.path.exists(target):
            raise AdapterError(EXIT_RECOVERY, f"generation {generation} target is missing", reason="generation_broken")
        if self.current_generation() == generation:
            return
        try:
            proc = self._run_nix_env(["--profile", str(self.profile), "--switch-generation", str(generation)])
        except AdapterError:
            proc = None
        if proc is not None and proc.returncode == 0 and self.current_generation() == generation:
            return
        # Equivalent of nix-env --switch-generation: relative symlink, as
        # nix-env/nix profile create it.
        _atomic_symlink(f"{self.name}-{generation}-link", self.profile)
        if self.current_generation() != generation:
            raise AdapterError(EXIT_RECOVERY, f"failed to switch to generation {generation}", reason="switch_failed")


# ---------------------------------------------------------------------------
# GC roots
# ---------------------------------------------------------------------------
class GcRoots:
    """Real GC roots for the candidate and the reserve (TASK.md section 3).

    A plain symlink is NOT a GC root: only a root registered with
    `nix-store --add-root <link> --indirect --realise <store_path>` (Nix
    records it under $NIX_STATE_DIR/gcroots/auto -> <link>) is honoured by
    the garbage collector.  `nix store add-root` does not exist in Nix 2.24.

    add() fails loudly (exit 7) when the root cannot be registered; has()
    verifies registration via `nix-store --query --roots <store_path>`, it
    never treats a dangling/plain symlink as proof.
    """

    def __init__(self, root_dir: Path, nix_store: str = "nix-store"):
        self.root_dir = root_dir
        self.nix_store = nix_store

    def root_for(self, ref: Ref) -> Path:
        name = "candidate-" + ref.id
        return self.root_dir / name

    def reserve_root_for(self, ref: Ref) -> Path:
        return self.root_dir / ("reserve-" + ref.id)

    def _run_nix_store(self, args: list[str], timeout: int = 120) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                [self.nix_store, *args],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except FileNotFoundError:
            raise AdapterError(
                EXIT_POLICY,
                f"nix-store binary not found: {self.nix_store!r} (nix-store --add-root is required for GC roots)",
                reason="nix_store_missing",
            )
        except subprocess.TimeoutExpired:
            raise AdapterError(EXIT_RECOVERY, "nix-store operation timed out", reason="nix_store_timeout")

    def add(self, ref: Ref, store_path: str, *, reserve: bool = False) -> Path:
        """Register *store_path* as a real indirect GC root at the link path.

        The root is created by nix-store (it replaces any existing symlink at
        the link path); the return value is the link path.  Raises
        AdapterError(EXIT_RECOVERY) when registration is not confirmed.
        """
        self.root_dir.mkdir(parents=True, exist_ok=True)
        link = self.reserve_root_for(ref) if reserve else self.root_for(ref)
        proc = self._run_nix_store(["--add-root", str(link), "--indirect", "--realise", store_path])
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            message = detail[-1] if detail else f"nix-store --add-root failed ({proc.returncode})"
            raise AdapterError(
                EXIT_RECOVERY,
                f"cannot register GC root {link} -> {store_path}: {message}",
                reason="gc_root_failed",
            )
        if not link.is_symlink() or os.path.realpath(link) != os.path.realpath(store_path):
            raise AdapterError(
                EXIT_RECOVERY,
                f"nix-store --add-root did not create {link} -> {store_path}",
                reason="gc_root_failed",
            )
        if not self._is_registered(link, store_path):
            raise AdapterError(
                EXIT_RECOVERY,
                f"GC root {link} is not registered for {store_path}",
                reason="gc_root_not_registered",
            )
        return link

    def _is_registered(self, link: Path, store_path: str) -> bool:
        """True when nix-store reports *link* as a root of *store_path*."""
        proc = self._run_nix_store(["--query", "--roots", store_path], timeout=60)
        if proc.returncode != 0:
            return False
        want = str(link)
        for line in (proc.stdout or "").splitlines():
            root = line.split(" -> ", 1)[0].strip()
            if root == want:
                return True
        return False

    def has(self, ref: Ref, *, reserve: bool = False) -> bool:
        """A root exists only if registered with nix, not merely a symlink."""
        link = self.reserve_root_for(ref) if reserve else self.root_for(ref)
        if not link.is_symlink():
            return False
        target = os.path.realpath(link)
        if not target or not os.path.exists(target):
            return False
        try:
            return self._is_registered(link, target)
        except AdapterError:
            return False

    def remove(self, ref: Ref, *, reserve: bool = False) -> None:
        """Drop the root link.  The indirect root record becomes stale and is
        pruned by Nix on the next GC / --query --roots."""
        link = self.reserve_root_for(ref) if reserve else self.root_for(ref)
        try:
            link.unlink()
        except FileNotFoundError:
            pass


# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------
def _make_candidate_ref(ref: Ref) -> Any:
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


class NixAdapter:
    """Delivery adapter for Nix: candidates are immutable store paths."""

    name = ADAPTER_NAME

    def __init__(self, paths: Paths | None = None):
        self.p = paths or Paths()
        self.p.guard()
        self.profile = NixProfile(self.p.profile, self.p.nix_env, store_root=self.p.store_root)
        self.gc = GcRoots(self.p.gc_roots, self.p.nix_store)

    # ---- metadata helpers ----------------------------------------------
    def _meta_path(self, candidate_id: str) -> Path:
        return self.p.candidates / (candidate_id + ".meta")

    def _read_meta(self, candidate_id: str) -> dict[str, str]:
        return _read_kv(self._meta_path(candidate_id))

    def _emit(self, payload: dict[str, Any], human: str) -> None:
        if os.environ.get("ZAPRET_OBSERVER_JSON") == "1":
            sys.stdout.write(json.dumps(payload, separators=(",", ":")) + "\n")
        else:
            sys.stdout.write(human + "\n")

    def _lock(self, name: str) -> Lock:
        return Lock(self.p.locks / f"{name}.lock", self.p.lock_timeout)

    # ---- candidate validation ------------------------------------------
    def _candidate_store_path(self, ref: Ref) -> str:
        """Resolve and validate the immutable store path for *ref*.

        The store path is either given explicitly in the ref (store_path)
        or read from the candidate metadata recorded by publish.  Its
        identity must match ref.hash.
        """
        store_path = ref.store_path or self._read_meta(ref.id).get("store_path", "")
        if not store_path:
            raise AdapterError(EXIT_POLICY, f"no store path recorded for candidate {ref.id!r}", reason="no_store_path")
        if not _safe_store_path(store_path, self.p.store_root):
            raise AdapterError(EXIT_POLICY, f"unsafe store path: {store_path!r}", reason="bad_store_path")
        digest = _store_path_digest(store_path)
        if digest.lower() != ref.hash.lower():
            raise AdapterError(EXIT_POLICY, "ref hash does not match the store path identity", reason="hash_mismatch")
        if not os.path.exists(store_path):
            raise AdapterError(EXIT_NO_DATA, f"store path missing: {store_path}", reason="store_path_missing")
        if not os.path.isdir(store_path):
            raise AdapterError(EXIT_POLICY, f"store path is not a directory: {store_path}", reason="bad_store_path")
        return store_path

    def _verify_candidate(self, ref: Ref) -> str:
        store_path = self._candidate_store_path(ref)
        meta = self._read_meta(ref.id)
        if meta:
            if meta.get("hash") and meta["hash"].lower() != ref.hash.lower():
                raise AdapterError(EXIT_POLICY, "candidate metadata hash mismatch", reason="hash_mismatch")
            if meta.get("store_path") and meta["store_path"] != store_path:
                raise AdapterError(EXIT_POLICY, "candidate metadata store_path mismatch", reason="store_path_mismatch")
            if meta.get("version") and meta["version"] != ref.version:
                raise AdapterError(EXIT_POLICY, "candidate metadata version mismatch", reason="version_mismatch")
            if meta.get("source") and meta["source"] != ref.source:
                raise AdapterError(EXIT_POLICY, "candidate metadata source mismatch", reason="source_mismatch")
        return store_path

    # ---- publish (used by the module hook / tests, not by the protocol) --
    def publish(self, candidate_id: str, store_path: str, *, source: str = ADAPTER_NAME, version: str = "") -> Ref:
        """Record a newly delivered store path as a discoverable candidate.

        Idempotent: re-publishing the same store path for the same id returns
        the same ref (a repeated notification never creates a second launch).
        """
        if not _valid_id(candidate_id):
            raise AdapterError(EXIT_BAD_REQUEST, f"unsafe candidate id: {candidate_id!r}")
        if not _safe_store_path(store_path, self.p.store_root):
            raise AdapterError(EXIT_POLICY, f"unsafe store path: {store_path!r}", reason="bad_store_path")
        if not os.path.isdir(store_path):
            raise AdapterError(EXIT_NO_DATA, f"store path missing: {store_path}", reason="store_path_missing")
        digest = _store_path_digest(store_path)
        with self._lock("publish"):
            self.p.candidates.mkdir(parents=True, exist_ok=True)
            existing = self._read_meta(candidate_id)
            if existing and existing.get("store_path") == store_path and existing.get("hash") == digest:
                return Ref(
                    id=candidate_id,
                    source=existing.get("source", source),
                    version=existing.get("version", version),
                    hash=digest,
                    proto=str(API_VERSION),
                    store_path=store_path,
                )
            _write_kv(
                self._meta_path(candidate_id),
                {
                    "id": candidate_id,
                    "source": source,
                    "version": version or existing.get("version", ""),
                    "hash": digest,
                    "store_path": store_path,
                    "proto": str(API_VERSION),
                    "published_at": _now(),
                },
            )
        return Ref(
            id=candidate_id,
            source=source,
            version=version,
            hash=digest,
            proto=str(API_VERSION),
            store_path=store_path,
        )

    # ---- contract operations -------------------------------------------
    def discover(self, **_kwargs: Any) -> Any:
        base = self.p.candidates
        found: list[dict[str, Any]] = []
        if base.is_dir():
            for child in sorted(base.iterdir()):
                if child.suffix != ".meta" or not child.is_file():
                    continue
                meta = _read_kv(child)
                cid = meta.get("id") or child.name[: -len(".meta")]
                if not _valid_id(cid) or not meta.get("store_path") or not meta.get("hash"):
                    continue
                if not os.path.exists(meta["store_path"]):
                    continue
                found.append(
                    {
                        "id": cid,
                        "source": meta.get("source", ADAPTER_NAME),
                        "version": meta.get("version", ""),
                        "hash": meta.get("hash", ""),
                        "store_path": meta.get("store_path", ""),
                        "proto": int(meta.get("proto", API_VERSION) or API_VERSION),
                    }
                )
        self._emit(
            {"api": API_VERSION, "adapter": ADAPTER_NAME, "candidates": found, "count": len(found)},
            "\n".join(item["id"] for item in found),
        )
        if not found:
            return None
        first = found[0]
        return Ref(
            id=first["id"],
            source=first["source"],
            version=first["version"],
            hash=first["hash"],
            proto=str(first["proto"]),
            store_path=first["store_path"],
        )

    def retain(self, ref: Ref) -> Any:
        ref = Ref.from_object(ref)
        ref.validate()
        store_path = self._verify_candidate(ref)
        with self._lock("retain"):
            self.p.claims.mkdir(parents=True, exist_ok=True)
            root = self.gc.add(ref, store_path)
            _write_kv(
                self.p.claims / f"{ref.id}.claim",
                {
                    "id": ref.id,
                    "hash": ref.hash,
                    "source": ref.source,
                    "version": ref.version,
                    "store_path": store_path,
                    "gc_root": str(root),
                    "proto": str(API_VERSION),
                    "claimed_at": _now(),
                },
            )
        self._emit(
            {"api": API_VERSION, "adapter": ADAPTER_NAME, "retained": True, "id": ref.id, "hash": ref.hash,
             "store_path": store_path, "gc_root": str(root)},
            f"retained {ref.id}",
        )
        return _make_candidate_ref(ref)

    def prepare(self, ref: Ref) -> Any:
        ref = Ref.from_object(ref)
        ref.validate()
        store_path = self._verify_candidate(ref)
        with self._lock("prepare"):
            self.p.staging.mkdir(parents=True, exist_ok=True)
            target = self.p.staging / ref.id
            meta = self.p.staging / (ref.id + ".meta")
            current_meta = _read_kv(meta)
            if (
                target.is_symlink()
                and os.readlink(target) == store_path
                and current_meta.get("hash") == ref.hash
                and current_meta.get("store_path") == store_path
            ):
                self._emit_launch_ref(ref, target, store_path)
                return _make_launch_ref(ref, target, entrypoint=store_path)
            # A staging entry is a stable symlink to the immutable store path:
            # the launcher gets one path that never changes, while the real
            # content stays in the Nix store (no copy, no mutable slot).
            tmp = self.p.staging / (".tmp." + ref.id + "." + str(os.getpid()))
            try:
                if tmp.is_symlink() or tmp.exists():
                    tmp.unlink()
                os.symlink(store_path, tmp)
                os.replace(tmp, target)
            except BaseException:
                try:
                    if tmp.is_symlink():
                        tmp.unlink()
                except OSError:
                    pass
                raise
            _write_kv(
                meta,
                {
                    "id": ref.id,
                    "hash": ref.hash,
                    "source": ref.source,
                    "version": ref.version,
                    "store_path": store_path,
                    "proto": str(API_VERSION),
                    "prepared_at": _now(),
                    "state": "staged",
                },
            )
            # Candidate + reserve stay reachable across GC.
            self.gc.add(ref, store_path)
        self._emit_launch_ref(ref, target, store_path)
        return _make_launch_ref(ref, target, entrypoint=store_path)

    def _emit_launch_ref(self, ref: Ref, target: Path, store_path: str) -> None:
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
                    "store_path": store_path,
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
                    f"store_path={store_path}",
                ]
            ),
        )

    def _active_meta(self) -> dict[str, str]:
        gen = self.profile.current_generation()
        if gen <= 0:
            return {}
        return self.profile.read_meta(gen)

    def select(self, ref: Ref, expected_active: Any = None) -> Any:
        ref = Ref.from_object(ref)
        ref.validate()
        if expected_active is None:
            raise AdapterError(EXIT_BAD_REQUEST, "select requires expectedActive", reason="missing_expected_active")
        if not isinstance(expected_active, str):
            expected_active = str(expected_active)
        store_path = self._verify_candidate(ref)
        with self._lock("select"):
            active = self._active_meta()
            current_id = active.get("id", "")
            current_store = active.get("store_path", "")
            if expected_active != current_id:
                raise AdapterError(
                    EXIT_REJECTED,
                    f"active changed: expected {expected_active!r}, found {current_id!r}",
                    reason="active_changed",
                )
            if current_id == ref.id and current_store == store_path:
                self._emit(
                    {
                        "api": API_VERSION,
                        "adapter": ADAPTER_NAME,
                        "selected": True,
                        "id": ref.id,
                        "hash": ref.hash,
                        "store_path": store_path,
                        "action": "unchanged",
                        "generation": self.profile.current_generation(),
                    },
                    f"selected {ref.id} (unchanged)",
                )
                return _make_launch_ref(ref, self.p.staging / ref.id, entrypoint=store_path)
            target = self.p.staging / ref.id
            meta = _read_kv(self.p.staging / (ref.id + ".meta"))
            if not target.is_symlink() or os.readlink(target) != store_path:
                raise AdapterError(EXIT_POLICY, f"candidate {ref.id!r} is not prepared", reason="not_prepared")
            if meta.get("hash") and meta["hash"].lower() != ref.hash.lower():
                raise AdapterError(EXIT_POLICY, f"candidate {ref.id!r} metadata hash mismatch", reason="hash_mismatch")
            # Keep the previous confirmed candidate rooted as the reserve.
            if current_id and current_store and _safe_store_path(current_store, self.p.store_root):
                prev_ref = Ref(id=current_id, source=active.get("source", ADAPTER_NAME),
                               version=active.get("version", ""), hash=_store_path_digest(current_store),
                               proto=str(API_VERSION), store_path=current_store)
                self.gc.add(prev_ref, current_store, reserve=True)
            self.gc.add(ref, store_path)
            gen = self.profile.switch_to_store_path(store_path)
            self.profile.write_meta(
                gen,
                {
                    "id": ref.id,
                    "hash": ref.hash,
                    "source": ref.source,
                    "version": ref.version,
                    "store_path": store_path,
                    "generation": str(gen),
                    "switched_at": _now(),
                    "kind": PROFILE_KIND,
                },
            )
        self._emit(
            {
                "api": API_VERSION,
                "adapter": ADAPTER_NAME,
                "selected": True,
                "id": ref.id,
                "hash": ref.hash,
                "store_path": store_path,
                "action": "switched",
                "generation": gen,
            },
            f"selected {ref.id} (switched to generation {gen})",
        )
        return _make_launch_ref(ref, target, entrypoint=store_path)

    def restore(self, previous: Any = None) -> Any:
        if isinstance(previous, bool):
            raise AdapterError(EXIT_BAD_REQUEST, "bad restore argument", reason="bad_request")
        if isinstance(previous, int):
            return self._restore_generation(int(previous))
        if isinstance(previous, str):
            if previous.isdigit():
                return self._restore_generation(int(previous))
            # A bare candidate id ("O1") or a KEY=VALUE ref text / ref file.
            if "=" not in previous and "/" not in previous and _valid_id(previous):
                return self._restore_by_id(previous)
            return self._restore_ref(Ref.from_arg(previous))
        ref: Ref | None = None
        if previous is not None:
            if hasattr(previous, "candidate"):
                candidate = previous.candidate
                ref = Ref.from_object(candidate)
            else:
                ref = Ref.from_object(previous)
            if ref.id:
                return self._restore_ref(ref)
        return self._restore_previous_generation()

    def _restore_generation(self, generation: int) -> Any:
        with self._lock("restore"):
            link = self.profile.parent / f"{self.profile.name}-{generation}-link"
            if not link.is_symlink() or not os.path.exists(os.path.realpath(link)):
                raise AdapterError(EXIT_RECOVERY, f"cannot restore generation {generation}: missing", reason="generation_missing")
            self.profile.rollback_to(generation)
            meta = self.profile.read_meta(generation)
            # A generation rolled back to becomes the reserve of the current one.
            target_path = os.path.realpath(link)
            if meta.get("id") and target_path:
                reserve_ref = Ref(
                    id=meta["id"],
                    source=meta.get("source", ADAPTER_NAME),
                    version=meta.get("version", ""),
                    hash=meta.get("hash", "") or _store_path_digest(target_path),
                    proto=str(API_VERSION),
                    store_path=target_path,
                )
                self.gc.add(reserve_ref, target_path, reserve=True)
        self._emit(
            {
                "api": API_VERSION,
                "adapter": ADAPTER_NAME,
                "selected": True,
                "id": meta.get("id") or None,
                "hash": meta.get("hash") or None,
                "store_path": os.path.realpath(link),
                "action": "restored",
                "generation": generation,
            },
            f"selected generation {generation} (restored)",
        )
        return _make_launch_ref(
            Ref(id=meta.get("id", ""), source=meta.get("source", ADAPTER_NAME), version=meta.get("version", ""),
                hash=meta.get("hash", ""), proto=str(API_VERSION), store_path=os.path.realpath(link)),
            self.p.staging / (meta.get("id", "") or "restored"),
            entrypoint=os.path.realpath(link),
        )

    def _restore_by_id(self, candidate_id: str) -> Any:
        """Restore the newest generation whose metadata names *candidate_id*."""
        with self._lock("restore"):
            matches = [
                row for row in self.profile.generations()
                if row["meta"].get("id") == candidate_id
            ]
            if not matches:
                raise AdapterError(EXIT_RECOVERY, f"cannot restore {candidate_id!r}: no generation for it", reason="generation_missing")
            row = matches[-1]
            target_gen = row["generation"]
            if not os.path.exists(row["path"]):
                raise AdapterError(EXIT_RECOVERY, f"cannot restore {candidate_id!r}: generation target missing", reason="generation_broken")
            self.profile.rollback_to(target_gen)
            meta = row["meta"]
            reserve_ref = Ref(
                id=candidate_id,
                source=meta.get("source", ADAPTER_NAME),
                version=meta.get("version", ""),
                hash=meta.get("hash", "") or _store_path_digest(row["path"]),
                proto=str(API_VERSION),
                store_path=row["path"],
            )
            self.gc.add(reserve_ref, row["path"], reserve=True)
        self._emit(
            {
                "api": API_VERSION,
                "adapter": ADAPTER_NAME,
                "selected": True,
                "id": candidate_id,
                "hash": meta.get("hash") or None,
                "store_path": row["path"],
                "action": "restored",
                "generation": target_gen,
            },
            f"selected {candidate_id} (restored to generation {target_gen})",
        )
        return _make_launch_ref(reserve_ref, self.p.staging / candidate_id, entrypoint=row["path"])

    def _restore_ref(self, ref: Ref) -> Any:
        ref.validate()
        store_path = ref.store_path or self._read_meta(ref.id).get("store_path", "")
        if not store_path or not _safe_store_path(store_path, self.p.store_root) or not os.path.isdir(store_path):
            raise AdapterError(EXIT_RECOVERY, f"cannot restore {ref.id!r}: store path missing", reason="store_path_missing")
        # Find the most recent generation whose meta/store path matches.
        with self._lock("restore"):
            matches = [
                row for row in self.profile.generations()
                if (row["meta"].get("id") == ref.id and row["meta"].get("store_path") == store_path)
                or (row["path"] == store_path)
            ]
            if not matches:
                raise AdapterError(EXIT_RECOVERY, f"cannot restore {ref.id!r}: no generation for it", reason="generation_missing")
            target_gen = matches[-1]["generation"]
            self.profile.rollback_to(target_gen)
            self.gc.add(ref, store_path, reserve=True)
        self._emit(
            {
                "api": API_VERSION,
                "adapter": ADAPTER_NAME,
                "selected": True,
                "id": ref.id,
                "hash": ref.hash,
                "store_path": store_path,
                "action": "restored",
                "generation": target_gen,
            },
            f"selected {ref.id} (restored to generation {target_gen})",
        )
        return _make_launch_ref(ref, self.p.staging / ref.id, entrypoint=store_path)

    def _restore_previous_generation(self) -> Any:
        """Roll the dedicated profile back to its previous generation.

        Like `nix-env --rollback` / `nix profile rollback`: if generations
        older than the current one exist, switch to the newest of them;
        otherwise (we already are on the oldest generation) switch to the
        newest generation, which is the previous active candidate in that
        case.
        """
        with self._lock("restore"):
            cur = self.profile.current_generation()
            gens = [row["generation"] for row in self.profile.generations()]
            if not gens:
                raise AdapterError(EXIT_RECOVERY, "no generation to restore", reason="no_generation")
            older = [g for g in gens if g < cur]
            if older:
                target_gen = max(older)
            else:
                newer = [g for g in gens if g > cur]
                if not newer:
                    raise AdapterError(EXIT_RECOVERY, "no previous generation to restore", reason="no_previous_generation")
                target_gen = max(newer)
            link = self.profile.parent / f"{self.profile.name}-{target_gen}-link"
            if not os.path.exists(os.path.realpath(link)):
                raise AdapterError(EXIT_RECOVERY, f"previous generation {target_gen} is broken", reason="generation_broken")
            self.profile.rollback_to(target_gen)
            meta = self.profile.read_meta(target_gen)
            target_path = os.path.realpath(link)
            if meta.get("id") and target_path:
                reserve_ref = Ref(
                    id=meta["id"],
                    source=meta.get("source", ADAPTER_NAME),
                    version=meta.get("version", ""),
                    hash=meta.get("hash", "") or _store_path_digest(target_path),
                    proto=str(API_VERSION),
                    store_path=target_path,
                )
                self.gc.add(reserve_ref, target_path, reserve=True)
        self._emit(
            {
                "api": API_VERSION,
                "adapter": ADAPTER_NAME,
                "selected": True,
                "id": meta.get("id") or None,
                "hash": meta.get("hash") or None,
                "store_path": os.path.realpath(link),
                "action": "restored",
                "generation": target_gen,
            },
            f"selected generation {target_gen} (restored previous)",
        )
        return _make_launch_ref(
            Ref(id=meta.get("id", ""), source=meta.get("source", ADAPTER_NAME), version=meta.get("version", ""),
                hash=meta.get("hash", ""), proto=str(API_VERSION), store_path=os.path.realpath(link)),
            self.p.staging / (meta.get("id", "") or "restored"),
            entrypoint=os.path.realpath(link),
        )

    def release(self, ref: Ref) -> Any:
        ref = Ref.from_object(ref)
        ref.validate()
        with self._lock("release"):
            active = self._active_meta()
            if active.get("id") == ref.id:
                raise AdapterError(EXIT_POLICY, f"refusing to release active candidate {ref.id!r}", reason="active_candidate")
            try:
                (self.p.claims / f"{ref.id}.claim").unlink()
            except FileNotFoundError:
                pass
            try:
                (self.p.staging / (ref.id + ".meta")).unlink()
            except FileNotFoundError:
                pass
            target = self.p.staging / ref.id
            if target.is_symlink():
                target.unlink()
            self.gc.remove(ref)
        self._emit(
            {"api": API_VERSION, "adapter": ADAPTER_NAME, "released": True, "id": ref.id},
            f"released {ref.id}",
        )
        return None

    # ---- informational (non-contract) ----------------------------------
    def status(self) -> int:
        active = self._active_meta()
        gens = self.profile.generations()
        payload = {
            "api": API_VERSION,
            "adapter": ADAPTER_NAME,
            "profile": str(self.p.profile),
            "current_generation": self.profile.current_generation(),
            "active": {"id": active.get("id", ""), "hash": active.get("hash", ""), "store_path": active.get("store_path", "")},
            "generations": gens,
            "gc_roots": sorted(p.name for p in self.p.gc_roots.iterdir()) if self.p.gc_roots.is_dir() else [],
        }
        self._emit(payload, json.dumps(payload, indent=2))
        return EXIT_OK


# ---- argument parsing ---------------------------------------------------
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
  restore [--previous ID | --generation N]
  release --ref-file FILE | --ref-text TEXT
  status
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
        adapter = NixAdapter(Paths())
        if command == "discover":
            ref = adapter.discover()
            return EXIT_OK if ref is not None else EXIT_NO_DATA
        if command == "retain":
            adapter.retain(_ref_from(flags, positional))
            return EXIT_OK
        if command == "prepare":
            adapter.prepare(_ref_from(flags, positional))
            return EXIT_OK
        if command == "select":
            ref = _ref_from(flags, positional)
            expected = flags.get("expected-active", flags.get("expectedActive"))
            if expected is None:
                raise AdapterError(EXIT_BAD_REQUEST, "select requires --expected-active")
            adapter.select(ref, expected)
            return EXIT_OK
        if command == "restore":
            previous = flags.get("previous")
            if previous is None and "generation" in flags:
                previous = flags["generation"]
            if previous is None and positional:
                previous = positional[0]
            adapter.restore(previous)
            return EXIT_OK
        if command == "release":
            adapter.release(_ref_from(flags, positional))
            return EXIT_OK
        if command == "status":
            return adapter.status()
        raise AdapterError(EXIT_BAD_REQUEST, f"unknown command: {command}")
    except AdapterError as exc:
        _diag(exc.message)
        return exc.exit_code
    except OSError as exc:
        _diag(f"os error: {exc}")
        return EXIT_RECOVERY


if __name__ == "__main__":
    sys.exit(main())
