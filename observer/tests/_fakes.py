"""Fake delivery adapters implementing the TASK.md section 4 contract.

Contract:
    discover() -> CandidateRef
    retain(ref)
    prepare(ref) -> LaunchRef
    select(ref, expectedActive)
    restore(previous)
    release(ref)

A ref carries id, source, version, hash and protocol version.  The fakes
record every call so tests can assert on ordering, idempotency and that an
activation never touches the zapret generation (Z1) when only the Observer
(O1 -> O2) is switched.
"""
from __future__ import annotations

import copy


class FakeRef:
    """Delivery reference with the fields required by TASK.md section 4."""

    def __init__(self, ref_id, *, source="fake", version="1.0.0", hash="0" * 64, protocol=1):
        self.id = ref_id
        self.source = source
        self.version = version
        self.hash = hash
        self.protocol = protocol

    def to_dict(self):
        return {
            "id": self.id,
            "source": self.source,
            "version": self.version,
            "hash": self.hash,
            "protocol": self.protocol,
        }

    def __eq__(self, other):
        return isinstance(other, FakeRef) and self.to_dict() == other.to_dict()

    def __hash__(self):
        return hash((self.id, self.source, self.version, self.hash, self.protocol))

    def __repr__(self):
        return "FakeRef(%r, source=%r, version=%r)" % (self.id, self.source, self.version)


class FakeAdapter:
    """In-memory adapter.  Subclasses flip failure modes to exercise rollback."""

    def __init__(self, name="fake"):
        self.name = name
        self.calls = []
        self.active = None
        self.previous = None
        self.retained = set()
        self.prepared = {}
        self.discoverable = []
        self.prepare_fails = set()
        self.select_fails = set()
        self.restore_fails = set()
        self._next_index = 0

    # -- contract ---------------------------------------------------------
    def discover(self):
        self.calls.append(("discover",))
        if not self.discoverable:
            return None
        return copy.copy(self.discoverable[0])

    def retain(self, ref):
        self.calls.append(("retain", ref.id))
        self.retained.add(ref.id)

    def prepare(self, ref):
        self.calls.append(("prepare", ref.id))
        if ref.id in self.prepare_fails:
            raise RuntimeError("prepare failed for %s" % ref.id)
        launch = FakeRef(
            "launch-" + ref.id,
            source=ref.source,
            version=ref.version,
            hash=ref.hash,
            protocol=ref.protocol,
        )
        self.prepared[ref.id] = launch
        return launch

    def select(self, ref, expected_active=None):
        self.calls.append(("select", ref.id, expected_active))
        if ref.id in self.select_fails:
            raise RuntimeError("select failed for %s" % ref.id)
        if expected_active is not None and self.active != expected_active:
            raise RuntimeError("active changed: expected %r got %r" % (expected_active, self.active))
        if self.active == ref.id:
            return  # repeated notification must not create a second run
        self.previous = self.active
        self.active = ref.id

    def restore(self, previous):
        prev_id = previous.id if hasattr(previous, "id") else previous
        self.calls.append(("restore", prev_id))
        if prev_id in self.restore_fails:
            raise RuntimeError("restore failed for %s" % prev_id)
        self.active = prev_id
        self.previous = None

    def release(self, ref):
        self.calls.append(("release", ref.id))
        self.retained.discard(ref.id)
        self.prepared.pop(ref.id, None)

    # -- assertions helpers ------------------------------------------------
    def selected_ids(self):
        return [c[1] for c in self.calls if c[0] == "select"]

    def restore_ids(self):
        return [c[1] for c in self.calls if c[0] == "restore"]

