"""Health probe abstraction and the service/worker probe.

A probe reports whether the *working* instance is doing its job. It never
changes strategy; the decision table (TASK.md section 6) is applied by the
caller:

    ok          - process alive, rules present, video fragment verified
    degraded    - reachable but the required media fragment is missing
    unknown     - no network / rate limited / auth needed / expired link
    failed      - process or rules are gone

``unknown`` never triggers a strategy change or quarantine.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field

from .util import atomic_write_text, pretty, utcnow

DEFAULT_TARGETS = {
    "control": {"url": "https://example.com/", "expect": "text/html"},
    "discord": {"url": "https://discord.com/", "expect": "text/html"},
    "youtube": {"url": "https://www.youtube.com/", "expect": "text/html"},
    "video_fragment": {"url": "https://redirector.googlevideo.com/", "expect": "video"},
}

RATE_LIMIT_STATUSES = {429, 503}
AUTH_STATUSES = {401, 403}


@dataclass
class ProbeResult:
    status: str = "unknown"  # ok | degraded | unknown | failed
    reason: str = "no_data"
    details: dict = field(default_factory=dict)
    checked_at: str = field(default_factory=utcnow)

    def as_dict(self):
        return {
            "status": self.status,
            "reason": self.reason,
            "checked_at": self.checked_at,
            "details": self.details,
        }

    @classmethod
    def from_dict(cls, data):
        return cls(
            status=data.get("status", "unknown"),
            reason=data.get("reason", "no_data"),
            details=data.get("details") or {},
            checked_at=data.get("checked_at") or utcnow(),
        )


class HealthProbe:
    """Base class for health probes."""

    def check(self, context=None) -> ProbeResult:
        raise NotImplementedError

    def reset(self):
        """Clear cached state before a fresh observation."""


class ScriptedHealthProbe(HealthProbe):
    """Deterministic probe for tests: returns a scripted sequence of results."""

    def __init__(self, results=None, default=None):
        self._results = list(results or [])
        self._default = default or ProbeResult("unknown", "no_data")
        self.calls = 0

    def check(self, context=None):
        self.calls += 1
        if self._results:
            result = self._results.pop(0) if len(self._results) > 1 else self._results[0]
        else:
            result = self._default
        if isinstance(result, dict):
            result = ProbeResult.from_dict(result) if "status" in result else ProbeResult(**result)
        elif isinstance(result, str):
            result = ProbeResult(result, result)
        return result


class FakeNetworkProbe:
    """Scriptable stand-in for the network checker used by :class:`MediaHealthProbe`.

    ``responses`` maps a target name to either an exception instance or a dict
    like ``{"status": 200, "body": "..."}``.
    """

    def __init__(self, responses=None):
        self.responses = dict(responses or {})

    def fetch(self, target, url, timeout=10.0):
        value = self.responses.get(target)
        if isinstance(value, BaseException):
            raise value
        if value is None:
            value = self.responses.get("*")
        if isinstance(value, BaseException):
            raise value
        if value is None:
            raise ConnectionError("no fake response for %s" % target)
        return value


class MediaHealthProbe(HealthProbe):
    """Probe a working instance against allowed control targets.

    The real network checker is injected (``fetcher`` has a ``fetch(name, url,
    timeout)`` method) so the probe stays testable and offline-safe.
    """

    def __init__(self, fetcher, *, targets=None, service_probe=None):
        self.fetcher = fetcher
        self.targets = dict(DEFAULT_TARGETS)
        if targets:
            self.targets.update(targets)
        self.service_probe = service_probe

    def check(self, context=None):
        context = context or {}
        details = {}
        status = "ok"
        reason = "ok"

        if self.service_probe is not None:
            service = self.service_probe.check(context)
            details["service"] = service.as_dict()
            if service.status != "ok":
                return ProbeResult("failed" if service.status == "failed" else service.status,
                                   service.reason or "service_not_ok", details)

        transient = None
        for name in ("control", "discord"):
            target = self.targets[name]
            try:
                response = self.fetcher.fetch(name, target["url"])
            except Exception as exc:  # network errors are unknown, not failure
                details[name] = {"error": type(exc).__name__, "message": str(exc)}
                transient = "network_unreachable"
                continue
            status_code = int(response.get("status", 0)) if isinstance(response, dict) else 0
            details[name] = {"http": status_code}
            if status_code in RATE_LIMIT_STATUSES:
                transient = "rate_limited"
            elif status_code in AUTH_STATUSES:
                transient = "auth_required"
            elif status_code == 0 or status_code >= 500:
                transient = "network_unreachable"
        if transient:
            return ProbeResult("unknown", transient, details)

        # Allowed test material: the redirector answering 200 is not enough;
        # require a non-empty media fragment with a plausible content type.
        target = self.targets["video_fragment"]
        try:
            response = self.fetcher.fetch("video_fragment", target["url"])
        except Exception as exc:
            details["video_fragment"] = {"error": type(exc).__name__, "message": str(exc)}
            return ProbeResult("unknown", "network_unreachable", details)
        status_code = int(response.get("status", 0)) if isinstance(response, dict) else 0
        body = (response.get("body") or b"") if isinstance(response, dict) else b""
        if isinstance(body, str):
            body = body.encode("utf-8")
        content_type = (response.get("content_type") or "").lower() if isinstance(response, dict) else ""
        details["video_fragment"] = {
            "http": status_code,
            "content_type": content_type,
            "bytes": len(body),
        }
        if status_code in RATE_LIMIT_STATUSES:
            return ProbeResult("unknown", "rate_limited", details)
        if status_code in AUTH_STATUSES:
            return ProbeResult("unknown", "auth_required", details)
        if status_code != 200:
            return ProbeResult("degraded", "video_fragment_unavailable", details)
        if len(body) < 1024:
            return ProbeResult("degraded", "video_fragment_empty", details)
        if content_type and not (content_type.startswith("video/") or content_type.startswith("application/octet-stream")):
            return ProbeResult("degraded", "video_fragment_wrong_type", details)
        return ProbeResult("ok", "ok", details)


class LocalServiceProbe:
    """Inspect the local worker/rules state without touching foreign rules."""

    def __init__(self, worker_check=None, rules_check=None):
        self._worker_check = worker_check
        self._rules_check = rules_check

    def check(self, context=None):
        context = context or {}
        worker_ok = self._worker_check() if self._worker_check else context.get("worker") == "running"
        rules_ok = self._rules_check() if self._rules_check else context.get("rules") == "ok"
        if not worker_ok:
            return ProbeResult("failed", "worker_missing", {"worker": "stopped"})
        if not rules_ok:
            return ProbeResult("failed", "rules_missing", {"rules": "missing"})
        return ProbeResult("ok", "ok", {"worker": "running", "rules": "ok"})


class HealthChecker:
    """Run a probe, persist the latest result, and expose a decision table."""

    def __init__(self, paths, probe):
        self.paths = paths
        self.probe = probe

    def run(self, context=None) -> ProbeResult:
        try:
            result = self.probe.check(context or {})
        except Exception as exc:
            result = ProbeResult("unknown", "probe_error", {"error": str(exc)})
        if not isinstance(result, ProbeResult):
            result = ProbeResult.from_dict(result)
        self._store(result)
        return result

    def last(self):
        try:
            with open(self.paths.health, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            return ProbeResult.from_dict(data)
        except (FileNotFoundError, json.JSONDecodeError):
            return ProbeResult("unknown", "no_data")

    def _store(self, result):
        atomic_write_text(self.paths.health, pretty(result.as_dict()))


def decide(result):
    """Map a probe result onto the TASK.md section 6 decision table."""
    if result.status == "ok":
        return "healthy"
    if result.status == "unknown":
        return "retry"  # back off, do not change strategy or quarantine
    if result.status == "degraded":
        return "autotune_candidate"  # repeatable degradation -> compare compatible strategies
    return "restore"  # failed -> restore the confirmed instance
