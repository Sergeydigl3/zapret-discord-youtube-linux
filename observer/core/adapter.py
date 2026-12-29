"""Delivery adapter protocol and an in-memory fake adapter for tests.

The Observer does not resolve OS dependencies or run system package managers.
A platform adapter only delivers an Observer candidate and manages its
slots; it never touches the active zapret generation. The protocol mirrors
TASK.md section 4:

    discover() -> CandidateRef
    retain(ref)
    prepare(ref) -> LaunchRef
    select(ref, expectedActive)
    restore(previous)
    release(ref)

Platform-specific implementations (Portage, pacman, Nix) live outside this
core package.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Optional, Protocol, runtime_checkable

from .errors import CandidateRejected, OpBusy, PolicyDenied

PROTOCOL_VERSION = 1


@dataclass(frozen=True)
class CandidateRef:
    """Identity of a deliverable candidate (Observer slot or zapret snapshot)."""

    id: str
    source: str
    version: str
    digest: str
    protocol: int = PROTOCOL_VERSION
    path: Optional[str] = None
    slot: Optional[str] = None

    def as_dict(self):
        return {
            "id": self.id,
            "source": self.source,
            "version": self.version,
            "digest": self.digest,
            "protocol": self.protocol,
            "path": self.path,
            "slot": self.slot,
        }


@dataclass(frozen=True)
class LaunchRef:
    """Resolved, launchable view of a candidate."""

    candidate: CandidateRef
    path: str
    entrypoint: Optional[str] = None
    digest: Optional[str] = None

    @property
    def id(self):
        return self.candidate.id

    def as_dict(self):
        data = self.candidate.as_dict()
        data.update({"launch_path": self.path, "entrypoint": self.entrypoint})
        return data


@runtime_checkable
class DeliveryAdapter(Protocol):
    """Protocol implemented by Portage, pacman, Nix and the test fake."""

    name: str

    def discover(self) -> Optional[CandidateRef]:
        ...

    def retain(self, ref: CandidateRef) -> None:
        ...

    def prepare(self, ref: CandidateRef) -> LaunchRef:
        ...

    def select(self, ref: CandidateRef, expected_active: Optional[str]) -> LaunchRef:
        ...

    def restore(self, previous: LaunchRef) -> None:
        ...

    def release(self, ref: CandidateRef) -> None:
        ...


class FakeAdapter:
    """Deterministic in-memory adapter used by unit tests.

    It records every call and enforces the same guards the real adapters
    must enforce: repeated notifications do not create a second launch, and a
    switch is refused when the active version changed since validation.
    """

    name = "fake"

    def __init__(self, *, candidates=None, active=None):
        self._candidates = {}
        self._launch = {}
        self.active = active
        self.previous = None
        self.calls = []
        self.retained = []
        self.released = []
        for ref in candidates or ():
            self.register(ref)

    def register(self, ref):
        if isinstance(ref, dict):
            ref = CandidateRef(**ref)
        self._candidates[ref.id] = ref
        return ref

    def _lookup(self, ref):
        # Accept CandidateRef, FakeRef-like duck types and bare ids so the
        # adapter works with any contract-compatible reference object.
        key = getattr(ref, "id", ref)
        found = self._candidates.get(key)
        if found is None:
            raise CandidateRejected("adapter does not know candidate %s" % key, reason="unknown_candidate")
        return found

    # -- protocol --------------------------------------------------------
    def discover(self):
        self.calls.append(("discover",))
        if not self._candidates:
            return None
        return next(iter(self._candidates.values()))

    def retain(self, ref):
        ref = self._lookup(ref)
        self.calls.append(("retain", ref.id))
        if ref.id not in self.retained:
            self.retained.append(ref.id)
        return ref

    def prepare(self, ref):
        ref = self._lookup(ref)
        self.calls.append(("prepare", ref.id))
        base_path = getattr(ref, "path", None)
        digest = getattr(ref, "digest", None) or getattr(ref, "hash", None)
        launch = LaunchRef(candidate=ref, path=base_path or "/nonexistent/%s" % ref.id,
                           entrypoint=os.path.join(base_path, "zapret") if base_path else None,
                           digest=digest)
        self._launch[ref.id] = launch
        return launch

    def select(self, ref, expected_active=None):
        ref = self._lookup(ref)
        self.calls.append(("select", ref.id, expected_active))
        if self.active == ref.id:
            # Repeated notification for an already active candidate: record
            # the call but do not launch a second instance or move previous.
            return self._launch.get(ref.id) or LaunchRef(
                candidate=ref, path=ref.path or "/nonexistent/%s" % ref.id, digest=ref.digest)
        if expected_active is not None and self.active != expected_active:
            raise OpBusy(
                "active changed since validation: expected %s, found %s" % (expected_active, self.active),
                reason="active_changed",
            )
        launch = self._launch.get(ref.id)
        if launch is None:
            base_path = getattr(ref, "path", None)
            digest = getattr(ref, "digest", None) or getattr(ref, "hash", None)
            launch = LaunchRef(candidate=ref, path=base_path or "/nonexistent/%s" % ref.id,
                               entrypoint=(os.path.join(base_path, "zapret") if base_path else None),
                               digest=digest)
            self._launch[ref.id] = launch
        self.previous = self.active
        self.active = ref.id
        return launch

    def restore(self, previous):
        self.calls.append(("restore", getattr(previous, "id", previous)))
        if isinstance(previous, LaunchRef):
            self.active = previous.candidate.id
        elif isinstance(previous, CandidateRef):
            self.active = previous.id
        else:
            self.active = previous
        return self.active

    def release(self, ref):
        ref = self._lookup(ref)
        self.calls.append(("release", ref.id))
        if ref.id not in self.released:
            self.released.append(ref.id)
        self._launch.pop(ref.id, None)
        return None


class Policy:
    """Administrator policy loaded from ``/etc/zapret/observer.json``.

    Absent policy means: local operator allowed, automatic updates allowed,
    no automatic zapret activation. Explicit policy can deny mutations or
    constrain sources.
    """

    DEFAULT = {
        "allow_activate": True,
        "allow_rollback": True,
        "allow_update": True,
        "allow_pin": True,
        "allowed_sources": None,
        "auto_activate": False,
        "require_confirmed_active": True,
    }

    def __init__(self, data=None):
        self.data = dict(self.DEFAULT)
        if data:
            self.data.update(data)

    @classmethod
    def load(cls, paths):
        try:
            import json
            with open(paths.policy_file, "r", encoding="utf-8") as fh:
                return cls(json.load(fh))
        except FileNotFoundError:
            return cls()
        except (OSError, ValueError):
            # A malformed policy must not silently enable everything: deny
            # mutations until the administrator fixes it.
            return cls({"allow_activate": False, "allow_rollback": False,
                        "allow_update": False, "allow_pin": False})

    def _check(self, key):
        if not self.data.get(key, True):
            raise PolicyDenied("operation %s is denied by administrator policy" % key,
                               reason="policy_denied")

    def allow(self, key):
        if not self.data.get(key, True):
            raise PolicyDenied("operation %s is denied by administrator policy" % key,
                               reason="policy_denied")
        return True

    def source_allowed(self, source):
        allowed = self.data.get("allowed_sources")
        if allowed is None:
            return True
        return source in allowed

    def require_source(self, source):
        """Raise PolicyDenied when *source* is not allowed; return True otherwise."""
        if not self.source_allowed(source):
            raise PolicyDenied("source %r is not allowed by administrator policy" % source,
                               reason="policy_denied")
        return True

    def as_dict(self):
        return dict(self.data)
