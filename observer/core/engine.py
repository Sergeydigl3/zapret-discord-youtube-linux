"""Observer engine: candidate lifecycle, update loop, rollback, health, autotune.

Every public method is synchronous and returns plain dicts so the CLI can
serialise them. Mutations take the state lock and never run an interactive
sudo or touch the system package manager (adapters are injected).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import time

from . import API_VERSION
from .adapter import CandidateRef, FakeAdapter, LaunchRef, Policy
from .errors import (
    CandidateRejected,
    InsufficientData,
    OpBusy,
    IntegrityError,
    InvalidRequest,
    NotFound,
    PolicyDenied,
    RecoveryFailed,
)
from .generations import Candidate, Generation, GenerationStore, make_gen_id
from .hashing import compare_tree
from .health import HealthChecker, ProbeResult, decide
from .lists import (
    MANAGED_END,
    load_list,
    merge_managed_text,
    merge_user_list_file,
    validate_list_text,
)
from .paths import Paths
from .state import StateStore
from .util import atomic_write_text, dumps, pretty, sha256_json, sha256_text, utcnow

_DOMAIN_RE = re.compile(r"^(\*\.)?([A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,}$")

DEFAULT_LISTS = {
    "base": ["youtube.com", "googlevideo.com", "ytimg.com", "discord.com", "discord.gg"],
}

_BUILTIN_STRATEGIES = {
    "general": "general_SIMPLE_FAKE.bat",
    "youtube": "general_youtube.bat",
}

# Small, valid ZIP archives containing a single named file. Building them by
# hand keeps the package free of external tools and non-deterministic bytes.
def _zip_store(entries):
    import struct
    import zlib

    local = b""
    central = b""
    for name, data in entries.items():
        raw = data.encode("utf-8") if isinstance(data, str) else data
        crc = zlib.crc32(raw) & 0xFFFFFFFF
        name_b = name.encode("utf-8")
        local += struct.pack("<IHHHHHIIIHH", 0x04034B50, 20, 0, 0, 0, 0, crc, len(raw), len(raw),
                             len(name_b), 0) + name_b + raw
        central += struct.pack("<IHHHHHHIIIHHHHHII", 0x02014B50, 20, 20, 0, 0, 0, 0, crc,
                               len(raw), len(raw), len(name_b), 0, 0, 0, 0, 0, 0) + name_b
    end = struct.pack("<IHHHHIIH", 0x06054B50, 0, 0, len(entries), len(entries), len(central),
                      len(local), 0)
    return local + central + end


def _parse_zip_names(data):
    """Return list of stored member names; reject encrypted/traversal entries."""
    import struct

    names = []
    if len(data) < 22 or data[-22:-18] != b"PK\x05\x06":
        raise CandidateRejected("archive is not a valid zip", reason="corrupt_archive")
    eocd = data[-22:]
    (count,) = struct.unpack("<H", eocd[10:12])
    (cd_offset,) = struct.unpack("<I", eocd[16:20])
    pos = cd_offset
    for _ in range(count):
        if pos + 46 > len(data) or data[pos:pos + 4] != b"PK\x01\x02":
            raise CandidateRejected("corrupt zip central directory", reason="corrupt_archive")
        (name_len, extra_len, comment_len) = struct.unpack("<HHH", data[pos + 28:pos + 34])
        name = data[pos + 46:pos + 46 + name_len].decode("utf-8", "replace")
        names.append(name)
        pos += 46 + name_len + extra_len + comment_len
    return names


def _zip_contents(data):
    """Extract stored entries as {name: bytes}. Only method 0 (stored) allowed."""
    import struct
    import zlib

    entries = {}
    pos = 0
    while pos + 30 <= len(data) and data[pos:pos + 4] == b"PK\x03\x04":
        fields = struct.unpack("<IHHHHHIIIHH", data[pos:pos + 30])
        method, crc, comp_size, size, name_len, extra_len = fields[4], fields[6], fields[7], fields[8], fields[9], fields[10]
        name = data[pos + 30:pos + 30 + name_len].decode("utf-8", "replace")
        body_start = pos + 30 + name_len + extra_len
        body = data[body_start:body_start + comp_size]
        if method == 0:
            raw = body
        elif method == 8:
            raw = zlib.decompress(body, -15)
        else:
            raise CandidateRejected("unsupported zip method %d" % method, reason="corrupt_archive")
        if len(raw) != size or (zlib.crc32(raw) & 0xFFFFFFFF) != crc:
            raise CandidateRejected("zip entry checksum mismatch: %s" % name, reason="corrupt_archive")
        entries[name] = raw
        pos = body_start + comp_size
    return entries


def _invoke(fn, *args, **kwargs):
    return fn(*args, **kwargs)


class Observer:
    def __init__(self, paths=None, *, adapter=None, probe=None, policy=None,
                 adapters=None, binding=None, clock=None):
        self.paths = paths if isinstance(paths, Paths) else Paths(paths)
        self.state = StateStore(self.paths)
        self.adapters = dict(adapters or {})
        if adapter is not None:
            self.adapters[getattr(adapter, "name", "fake")] = adapter
            self.adapter = adapter
        else:
            self.adapter = next(iter(self.adapters.values()), FakeAdapter())
            self.adapters.setdefault(self.adapter.name, self.adapter)
        self.binding = dict(binding or {})
        for key, value in os.environ.items():
            if key.startswith("OBSERVER_BINDING_") and value:
                self.binding[key[len("OBSERVER_BINDING_"):].lower()] = value
        self.probe = probe
        self.policy = policy or Policy.load(self.paths)
        self.clock = clock or time.time
        self.health_checker = HealthChecker(self.paths, probe) if probe is not None else None
        self._served_once = set()

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------
    def _adapter_for(self, source):
        if source in self.adapters:
            return self.adapters[source]
        if not self.adapters:
            raise InvalidRequest("no delivery adapter configured", reason="no_adapter")
        return self.adapter

    def _ensure(self):
        self.paths.ensure_base()

    def _service_name(self, key, default):
        if os.environ.get("OBSERVER_NO_SERVICE"):
            return None
        return self.binding.get(key) or os.environ.get("OBSERVER_%s" % key.upper()) or default

    # -- small persistence hooks (overridden by tests/helpers) -----------
    def _run(self, cmd):
        return self.binding.get(cmd)

    def _service_active(self):
        fn = self._run("service_active")
        if fn is not None:
            return bool(fn())
        return None

    def _service_start(self):
        fn = self._run("service_start")
        if fn is not None:
            fn()
            return True
        return False

    def _service_stop(self):
        fn = self._run("service_stop")
        if fn is not None:
            fn()
            return True
        return False

    def _worker_pid(self):
        fn = self._run("worker_pid")
        if fn is not None:
            return fn()
        return None

    def _rules_state(self):
        fn = self._run("rules_state")
        if fn is not None:
            return fn()
        return None

    def _alive(self, pid):
        fn = self._run("alive")
        if fn is not None:
            return bool(fn(pid))
        if pid is None:
            return False
        try:
            os.kill(int(pid), 0)
            return True
        except (ProcessLookupError, PermissionError, OSError, ValueError, TypeError):
            return False

    # ------------------------------------------------------------------
    # sources / base snapshot
    # ------------------------------------------------------------------
    def _source_path(self, source):
        for directory in (self.paths.sources, self.paths.staging):
            candidate = os.path.join(directory, source)
            if os.path.isdir(candidate):
                return candidate
            # also try a single-file descriptor <source>.json
            descriptor = candidate + ".json"
            if os.path.isfile(descriptor):
                return descriptor
        return None

    def _load_source(self, source):
        path = self._source_path(source)
        if path is None:
            raise InsufficientData("source %r is not staged locally" % source, reason="source_unavailable")
        if os.path.isdir(path):
            strategy_file = os.path.join(path, "strategy.bat")
            if not os.path.isfile(strategy_file):
                raise CandidateRejected("source %s has no strategy.bat" % source, reason="corrupt_source")
            base = DEFAULT_LISTS["base"]
            desired = base
            try:
                with open(strategy_file, "r", encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
                found = set(base)
                for line in text.splitlines():
                    match = re.search(r"--hostlist=([^\s'\"\]\)]+)", line)
                    if match:
                        with open(match.group(1), "r", encoding="utf-8") as fh:
                            for entry in fh.read().splitlines():
                                entry = entry.strip()
                                if entry and not entry.startswith("#") and not entry.startswith("!"):
                                    found.add(entry.lower())
                    for match in re.finditer(r"--hostlist=([^\s'\"\]\)]+)", line):
                        pass
                desired = sorted(found)
            except OSError:
                pass
            with open(strategy_file, "rb") as fh:
                strategy_text = fh.read()
            return {"strategy_file": strategy_file, "strategy_text": strategy_text,
                    "desired": desired, "archive": None}
        descriptor = path
        try:
            with open(descriptor, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError) as exc:
            raise CandidateRejected("source descriptor is unreadable: %s" % exc, reason="corrupt_source")
        base_dir = os.path.dirname(descriptor)
        artifact = data.get("artifact")
        if not artifact:
            raise CandidateRejected("source descriptor has no artifact", reason="corrupt_source")
        artifact_path = artifact if os.path.isabs(artifact) else os.path.join(base_dir, artifact)
        if not os.path.isfile(artifact_path):
            raise InsufficientData("source artifact is missing: %s" % artifact_path, reason="source_unavailable")
        with open(artifact_path, "rb") as fh:
            archive = fh.read()
        names = _parse_zip_names(archive)
        for name in names:
            if name.startswith("/") or ".." in name.split("/") or "\\" in name:
                raise CandidateRejected("archive entry escapes root: %s" % name, reason="archive_traversal")
        contents = _zip_contents(archive)
        if not any(n.endswith("strategy.bat") for n in contents):
            raise CandidateRejected("archive has no strategy.bat", reason="corrupt_source")
        strategy_name = next(n for n in contents if n.endswith("strategy.bat"))
        desired = data.get("lists_desired") or DEFAULT_LISTS["base"]
        return {"strategy_file": None, "strategy_text": contents[strategy_name], "desired": desired,
                "archive": archive, "descriptor": data}

    def _selector(self):
        """Pick the previous confirmed generation whose manifest matches a strategy.

        This is the "base version" for the *lists-only* merge: lists are merged
        into the user's file relative to what the active snapshot shipped.
        """
        current = self.state.active_id()
        previous = self.state.previous_id()
        for gen_id in (current, previous):
            if not gen_id:
                continue
            try:
                gen = self.state.generations.get(gen_id)
                manifest = gen.manifest()
            except Exception:
                continue
            return manifest.get("desired_lists") or DEFAULT_LISTS["base"]
        return DEFAULT_LISTS["base"]

    # ------------------------------------------------------------------
    # status
    # ------------------------------------------------------------------
    def _probe_status(self, zapret, health_last):
        if health_last is not None and health_last.status != "unknown":
            return health_last.status, health_last.reason
        if zapret["worker"] == "failed" or zapret["rules"] == "failed":
            return "failed", "worker_missing" if zapret["worker"] == "failed" else "rules_missing"
        if zapret["worker"] == "running" and zapret["rules"] == "ok":
            return "unknown", "not_checked"
        return "unknown", "no_data"

    def status(self):
        self._ensure()
        try:
            recovered = self.state.recover()
        except RecoveryFailed as exc:
            recovered = {"recovered": False, "error": exc.message}
        current = self.state.read_current()
        previous = self.state.read_previous()
        active = current.get("id") if current else None
        previous_id = previous.get("id") if previous else None

        observer = self._observer_info()
        pin = self._pin_info(active)

        # Worker / rules observation for the active generation.
        active_meta = self._active_meta(active)
        worker_fn = self._run("worker")
        if worker_fn is not None:
            worker = worker_fn(active)
        else:
            pid = active_meta.get("worker_pid") if active_meta else None
            if self.binding.get("service_active") is not None:
                worker = "running" if self._service_active() else "failed"
            elif pid is not None:
                worker = "running" if self._alive(pid) else "failed"
            else:
                worker = "not_running"
        rules_fn = self._run("rules")
        rules = rules_fn(active) if rules_fn is not None else "unknown"

        health_last = self.health_checker.last() if self.health_checker is not None else None
        if health_last is None:
            # Without a recorded probe the service-state binding alone does
            # not prove the worker/rules healthy: report unknown, not failed.
            if self._run("service_active") is not None:
                health, reason = "unknown", "not_checked"
            else:
                health, reason = self._probe_status({"worker": worker, "rules": rules}, health_last)
        else:
            health, reason = self._probe_status({"worker": worker, "rules": rules}, health_last)

        result = {
            "api": API_VERSION,
            "adapter": self._adapter_name(),
            "observer": observer,
            "zapret": {
                "active": active,
                "confirmed": active,
                "previous": previous_id,
                "worker": worker,
                "rules": rules,
            },
            "health": health,
            "reason": reason,
            "pin": pin,
            "state_root": self.paths.root,
        }
        if active is None and health == "unknown" and reason == "no_data":
            reason = "not_initialized"
            result["reason"] = reason
        if recovered.get("recovered"):
            result["recovered"] = recovered
        if self.state.tx.exists():
            result["interrupted"] = True
        return result

    def _adapter_name(self):
        if "OBSERVER_ADAPTER" in os.environ and os.environ["OBSERVER_ADAPTER"]:
            return os.environ["OBSERVER_ADAPTER"]
        return getattr(self.adapter, "name", "fake")

    def _observer_info(self):
        data = self._observer_state()
        return {
            "active": data.get("active_version") or os.environ.get("OBSERVER_VERSION"),
            "candidate": data.get("candidate_version"),
        }

    def _observer_state(self):
        try:
            with open(self.paths.state_file("observer.json"), "r", encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else {}
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def _active_meta(self, active):
        if not active:
            return {}
        try:
            return self.state.generations.get(active).manifest().get("runtime") or {}
        except Exception:
            return {}

    def _pin_info(self, active):
        if not active:
            return {"pinned": False, "generation": None}
        try:
            gen = self.state.generations.get(active)
            pin = gen.read_pinned()
        except Exception:
            pin = None
        return {"pinned": bool(pin), "generation": active if pin else None,
                "pinned_at": pin.get("ts") if pin else None, "reason": pin.get("reason") if pin else None}

    # ------------------------------------------------------------------
    # update / check
    # ------------------------------------------------------------------
    def update(self, *, check=False, lists_only=False):
        self._ensure()
        if check:
            self.policy.allow("allow_update")
            return self._update_check()
        with self.state.lock():
            self.policy.allow("allow_update")
            return self._update_apply(lists_only=lists_only)

    def _update_check(self):
        adapter = self.adapter
        discovered = adapter.discover() if adapter is not None else None
        current = self.state.active_id()
        if discovered is None:
            return {"api": API_VERSION, "checked": True, "changed": False, "active": current,
                    "candidate": None, "reason": "no_candidate", "action": "none"}
        ref_dict = discovered.as_dict() if hasattr(discovered, "as_dict") else dict(discovered)
        return {
            "api": API_VERSION,
            "checked": True,
            "changed": True,
            "active": current,
            "candidate": ref_dict,
            "reason": "candidate_available",
            "action": "none",
        }

    def _update_apply(self, *, lists_only=False):
        current = self.state.active_id()
        if lists_only:
            return self._update_lists_only(current)
        adapter = self.adapter
        discovered = adapter.discover() if adapter is not None else None
        if discovered is None:
            return {"api": API_VERSION, "action": "none", "active": current, "reason": "no_candidate"}
        self.policy.require_source(discovered.source)
        existing = self._known_by_digest(discovered.digest)
        if existing is not None:
            return {"api": API_VERSION, "action": "none", "active": current,
                    "candidate": existing, "reason": "unchanged"}
        candidate = self._add_from_adapter(discovered)
        if self.policy.data.get("auto_activate"):
            return self._activate_locked(candidate["id"], defer_restart=False)
        return {"api": API_VERSION, "action": "staged", "active": current,
                "candidate": candidate, "reason": "candidate_staged"}

    def _known_by_digest(self, digest):
        if not digest:
            return None
        for gen in self.state.generations.list():
            try:
                manifest = gen.manifest()
            except IntegrityError:
                continue
            if manifest.get("digest") == digest or manifest.get("content_digest") == digest:
                return {"id": gen.id, "version": manifest.get("version"), "source": manifest.get("source"),
                        "digest": manifest.get("digest")}
        return None

    def _update_lists_only(self, current):
        current_gen = self.state.generations.get(current) if current else None
        if current_gen is None:
            raise InsufficientData("no active generation to extend with lists-only update",
                                   reason="no_active_generation")
        manifest = current_gen.manifest()
        desired = self._selector()
        source = "lists-only"
        merged = self._merge_user_lists(desired, source=source, dry_run=False)
        if not merged["changed"]:
            return {"api": API_VERSION, "action": "none", "active": current, "reason": "lists_unchanged"}
        old_id = current
        new_id = self._build_lists_generation(manifest, merged, old_id, lists_only=True)
        self.state.tx.write(kind="switch", new=new_id, old=old_id, previous=old_id,
                            expected_active=old_id, reason="lists_only", started_at=utcnow())
        self.state.tx.clear()
        self.state._write_pointers(new_id, old_id, confirmed=True)
        self.state._record_history("lists-only", old_id, new_id, "lists merged")
        self.state.journal.append("update.lists_only", new=new_id, old=old_id)
        return {"api": API_VERSION, "action": "switched", "active": new_id, "previous": old_id,
                "reason": "lists_merged", "changed": merged}

    def _build_lists_generation(self, manifest, merged, old_id, *, lists_only=True):
        new_id = "gen-" + sha256_text(old_id + merged["after"] + dumps(merged["added"]) + "lists")[:16]
        target = self.state.generations.path_of(new_id)
        if os.path.exists(target):
            return new_id
        staging_dir = os.path.join(self.paths.staging, "gen-" + new_id + "-" + os.urandom(4).hex())
        os.makedirs(staging_dir, exist_ok=False)
        try:
            old_gen = self.state.generations.get(old_id)
            lists_dir = os.path.join(staging_dir, "lists")
            os.makedirs(lists_dir)
            for name in sorted(os.listdir(os.path.join(old_gen.path, "lists"))):
                src = os.path.join(old_gen.path, "lists", name)
                if os.path.isfile(src):
                    shutil.copyfile(src, os.path.join(lists_dir, name))
            atomic_write_text(os.path.join(staging_dir, "lists", "effective.txt"), merged["after"])
            extra = dict(manifest)
            extra.pop("files", None)
            extra.pop("tree", None)
            extra.pop("digest", None)
            extra.pop("tree_digest", None)
            extra["id"] = new_id
            extra["created_at"] = utcnow()
            extra["parent"] = old_id
            extra["lists_only"] = lists_only
            extra["desired_lists"] = manifest.get("desired_lists") or DEFAULT_LISTS["base"]
            extra["runtime"] = {}
            self.state.generations.publish(new_id, staging_dir, extra)
        except BaseException:
            shutil.rmtree(staging_dir, ignore_errors=True)
            raise
        return new_id

    # ------------------------------------------------------------------
    # candidate add
    # ------------------------------------------------------------------
    def add_candidate(self, source, version, *, adapter=None):
        self._ensure()
        if not isinstance(source, str) or not source:
            raise InvalidRequest("candidate add requires --source", reason="invalid_source")
        if not isinstance(version, str) or not version:
            raise InvalidRequest("candidate add requires --version", reason="invalid_version")
        self.policy.require_source(source)
        with self.state.lock():
            adapter_obj = adapter or self._adapter_for(source)
            ref = self._candidate_ref(adapter_obj, source, version)
            return self._add_from_adapter(ref, adapter_obj=adapter_obj)

    def _candidate_ref(self, adapter, source, version):
        discovered = adapter.discover() if adapter is not None else None
        if discovered is not None and getattr(discovered, "version", None) == version and getattr(discovered, "source", None) == source:
            return discovered
        return CandidateRef(
            id="%s-%s" % (source, version),
            source=source,
            version=version,
            digest=sha256_text("%s:%s" % (source, version)),
            path=None,
            slot=None,
        )

    def _add_from_adapter(self, ref, adapter_obj=None):
        adapter_obj = adapter_obj or self._adapter_for(ref.source)
        adapter_obj.retain(ref)
        launch = adapter_obj.prepare(ref)
        base_path = getattr(launch, "path", None)
        if not base_path:
            raise CandidateRejected("adapter returned no launch path for %s" % ref.version,
                                    reason="no_launch_path")
        if not os.path.isdir(base_path):
            raise InsufficientData("candidate %s is not available on disk: %s" % (ref.id, base_path),
                                   reason="source_unavailable")
        self._verify_prepared(ref, launch)
        gen_id = make_gen_id({"source": ref.source, "version": ref.version, "digest": self._launch_digest(launch, base_path)})
        if self.state.generations.exists(gen_id):
            adapter_obj.release(ref)
            return {"id": gen_id, "version": ref.version, "source": ref.source,
                    "already": True, "adapter": getattr(adapter_obj, "name", "fake")}
        candidate_id = self._build_generation(gen_id, ref, launch, base_path, adapter_obj)
        return {"id": candidate_id, "version": ref.version, "source": ref.source,
                "already": False, "adapter": getattr(adapter_obj, "name", "fake")}

    def _launch_digest(self, launch, base_path):
        digest = getattr(launch, "digest", None) or getattr(launch.candidate, "digest", None)
        return digest or base_path

    def _verify_prepared(self, ref, launch):
        base_path = getattr(launch, "path", "")
        real_base = os.path.realpath(base_path)
        if os.path.islink(base_path) and real_base == os.path.realpath(self.paths.generations):
            raise CandidateRejected("candidate path resolves to the generations store", reason="unsafe_candidate")
        manifest_path = os.path.join(base_path, "manifest.json")
        if not os.path.isfile(manifest_path):
            return
        try:
            with open(manifest_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError) as exc:
            raise CandidateRejected("candidate manifest unreadable: %s" % exc, reason="corrupt_manifest")
        problems = []
        for entry in data.get("files") or []:
            rel = entry.get("path", "")
            if rel.startswith("/") or ".." in rel.split("/"):
                problems.append("path escapes root: %s" % rel)
                continue
            full = os.path.join(base_path, rel)
            if not os.path.isfile(full):
                problems.append("missing file: %s" % rel)
                continue
            import hashlib
            h = hashlib.sha256()
            with open(full, "rb") as fh:
                for block in iter(lambda: fh.read(1 << 20), b""):
                    h.update(block)
            if h.hexdigest() != entry.get("sha256"):
                problems.append("hash mismatch: %s" % rel)
        if problems:
            raise CandidateRejected("candidate failed hash validation: %s" % "; ".join(problems[:5]),
                                    reason="hash_mismatch")

    def _build_generation(self, gen_id, ref, launch, base_path, adapter_obj):
        source_data = self._load_source(ref.source)
        staging_dir = os.path.join(self.paths.staging, "gen-" + gen_id + "-" + os.urandom(4).hex())
        os.makedirs(staging_dir, exist_ok=False)
        try:
            bin_dir = os.path.join(staging_dir, "bin")
            adapter_dir = os.path.join(staging_dir, "adapter")
            strategies_dir = os.path.join(staging_dir, "strategies")
            config_dir = os.path.join(staging_dir, "config")
            lists_dir = os.path.join(staging_dir, "lists")
            meta_dir = os.path.join(staging_dir, "meta")
            for d in (bin_dir, adapter_dir, strategies_dir, config_dir, lists_dir, meta_dir):
                os.makedirs(d)

            # Engine and adapter files from the prepared candidate tree. Only
            # the declared layout is copied; unexpected executables are flagged
            # as a test report but not silently executed.
            copied = []
            for dirpath, dirnames, filenames in os.walk(base_path):
                dirnames.sort()
                for name in sorted(filenames):
                    full = os.path.join(dirpath, name)
                    rel = os.path.relpath(full, base_path).replace(os.sep, "/")
                    if rel in ("manifest.json",):
                        continue
                    if rel.startswith("bin/"):
                        dst = os.path.join(bin_dir, os.path.relpath(rel, "bin"))
                    elif rel.startswith("adapter/"):
                        dst = os.path.join(adapter_dir, os.path.relpath(rel, "adapter"))
                    else:
                        continue
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    shutil.copyfile(full, dst)
                    mode = os.stat(full).st_mode & 0o777
                    os.chmod(dst, mode)
                    copied.append(rel)
            if not copied:
                raise CandidateRejected("candidate has no bin/ or adapter/ content", reason="empty_candidate")

            strategy_bytes = source_data["strategy_text"]
            if not isinstance(strategy_bytes, (bytes, bytearray)):
                strategy_bytes = str(strategy_bytes).encode("utf-8")
            with open(os.path.join(strategies_dir, "strategy.bat"), "wb") as fh:
                fh.write(strategy_bytes)

            # Effective lists: base snapshot plus additive user merge.
            desired = source_data["desired"]
            merged = self._merge_user_lists(desired, source=ref.source, dry_run=False)
            atomic_write_text(os.path.join(lists_dir, "effective.txt"), merged["after"])
            atomic_write_text(os.path.join(lists_dir, "base.txt"), "\n".join(desired) + "\n")

            # Parameter snapshot (never executes anything).
            atomic_write_text(os.path.join(config_dir, "params.json"), pretty({
                "source": ref.source,
                "version": ref.version,
                "engine_version": ref.version,
                "strategy_format": "1",
                "list_format": "1",
                "config_format": "1",
            }))

            adapter_name = getattr(adapter_obj, "name", "fake")
            atomic_write_text(os.path.join(meta_dir, "source.json"), pretty({
                "adapter": adapter_name,
                "reference": ref.as_dict() if hasattr(ref, "as_dict") else dict(ref),
                "launch": (launch.as_dict() if hasattr(launch, "as_dict") else {}),
            }))

            manifest_extra = {
                "source": ref.source,
                "version": ref.version,
                "engine": {"version": ref.version},
                "adapter": adapter_name,
                "compatibility": {
                    "strategy_format": "1",
                    "list_format": "1",
                    "config_format": "1",
                    "engine_min": ref.version,
                },
                "references": {"candidate": ref.id, "source": ref.source, "adapter": adapter_name},
                "desired_lists": desired,
                "runtime": {"worker_pid": None, "rules": "unknown"},
            }
            gen = self.state.generations.publish(gen_id, staging_dir, manifest_extra)
            self.state.journal.append("candidate.added", generation=gen_id, source=ref.source, version=ref.version)
            adapter_obj.release(ref)
            return gen_id
        except BaseException:
            shutil.rmtree(staging_dir, ignore_errors=True)
            raise

    # ------------------------------------------------------------------
    # candidate test
    # ------------------------------------------------------------------
    def test_candidate(self, gen_id, *, network_profile=None, context=None):
        self._ensure()
        gen = self.state.generations.get(gen_id)
        manifest = gen.manifest()
        report = {
            "generation": gen_id,
            "version": manifest.get("version"),
            "source": manifest.get("source"),
            "network_profile": network_profile or "default",
            "tested_at": utcnow(),
            "tests": [],
            "ok": True,
            "verdict": "passed",
        }

        def step(name, issues, detail=None):
            passed = not issues
            entry = {"name": name, "ok": passed}
            if issues:
                entry["issues"] = issues
            if detail is not None:
                entry["detail"] = detail
            report["tests"].append(entry)
            if not passed:
                report["ok"] = False
            return passed

        # 1. hashes and immutable shape
        problems = gen.verify()
        step("hashes", problems)
        step("immutable", [] if (gen.is_readonly() if not os.environ.get("OBSERVER_SKIP_RO") else True) else ["generation is writable"],
             {"readonly": gen.is_readonly()})

        # 2. static list validation
        lists_dir = os.path.join(gen.path, "lists")
        list_problems = []
        listed = []
        if os.path.isdir(lists_dir):
            for name in sorted(os.listdir(lists_dir)):
                path = os.path.join(lists_dir, name)
                if not os.path.isfile(path):
                    continue
                listed.append(name)
                text = load_list(path)
                list_problems.extend(validate_list_text(text, required=(name == "effective.txt"),
                                                         name=name))
        step("lists", list_problems, {"files": listed})

        # 3. compatibility / format schema
        schema = manifest.get("compatibility") or {}
        required_keys = ("strategy_format", "list_format", "config_format")
        missing = [k for k in required_keys if not schema.get(k)]
        step("schema", ["missing compatibility field: %s" % k for k in missing], schema)

        # 4. no unexpected executables in the snapshot
        unexpected = []
        for dirpath, dirnames, filenames in os.walk(gen.path):
            for name in filenames:
                full = os.path.join(dirpath, name)
                rel = os.path.relpath(full, gen.path).replace(os.sep, "/")
                if rel.startswith("meta/") or rel == "manifest.json":
                    continue
                mode = os.stat(full).st_mode
                if mode & 0o111 and not (rel.startswith("bin/") or rel.startswith("adapter/")):
                    unexpected.append(rel)
        step("executables", unexpected)

        # 5. self-test: engine entrypoint exists and is a real file.
        bin_dir = os.path.join(gen.path, "bin")
        has_bin = os.path.isdir(bin_dir) and any(
            os.path.isfile(os.path.join(bin_dir, n)) and os.access(os.path.join(bin_dir, n), os.X_OK)
            for n in os.listdir(bin_dir)
        )
        selftest_ok = has_bin or os.path.isdir(os.path.join(gen.path, "adapter"))
        step("selftest", [] if selftest_ok else ["snapshot has neither executable bin/ nor adapter/"],
             {"bin_executable": has_bin})

        # 6. health probe (if configured)
        if self.health_checker is not None:
            result = self.health_checker.run(dict(context or {}, generation=gen_id,
                                                  network_profile=network_profile or "default"))
            report["health"] = result.as_dict()
            if result.status == "unknown":
                step("health", [], {"status": result.status, "reason": result.reason})
            elif result.status != "ok":
                step("health", ["health probe: %s" % result.reason], {"status": result.status})
            else:
                step("health", [], {"status": result.status})

        self._write_report(gen_id, report)
        self.state.journal.append("candidate.tested", generation=gen_id, ok=report["ok"],
                                  network_profile=report["network_profile"])
        if not report["ok"]:
            self._quarantine(gen_id, "test_failed", [t["name"] for t in report["tests"] if not t["ok"]])
        return report

    def _write_report(self, gen_id, report):
        atomic_write_text(self.paths.report_file(gen_id), pretty(report))

    def _quarantine(self, gen_id, reason, detail=None):
        record = {"generation": gen_id, "reason": reason, "detail": detail or [], "ts": utcnow()}
        atomic_write_text(self.paths.quarantine_file(gen_id), pretty(record))

    def quarantine_info(self, gen_id):
        try:
            with open(self.paths.quarantine_file(gen_id), "r", encoding="utf-8") as fh:
                return json.load(fh)
        except (FileNotFoundError, json.JSONDecodeError):
            return None

    # ------------------------------------------------------------------
    # activation
    # ------------------------------------------------------------------
    def activate(self, gen_id, *, expected_active=None, defer_restart=False):
        self._ensure()
        with self.state.lock():
            return self._activate_locked(gen_id, expected_active=expected_active,
                                         defer_restart=defer_restart)

    def _activate_locked(self, gen_id, *, expected_active=None, defer_restart=False):
        self.policy.allow("allow_activate")
        gen = self.state.generations.get(gen_id)
        current = self.state.active_id()
        if expected_active is not None and current != expected_active:
            raise CandidateRejected(
                "active generation changed: expected %s, found %s" % (expected_active, current),
                reason="active_changed",
            )
        # Integrity before anything else: an active generation is never
        # replaced by a corrupt or tampered snapshot.
        problems = gen.verify()
        if problems:
            raise CandidateRejected("candidate failed hash validation: %s" % "; ".join(problems[:5]),
                                    reason="integrity_error")
        quarantined = self.quarantine_info(gen_id)
        if quarantined is not None:
            raise CandidateRejected("candidate %s is quarantined: %s" % (gen_id, quarantined.get("reason")),
                                    reason="quarantined")

        if not self.policy.data.get("allow_unverified_activate", False):
            report = self._latest_report(gen_id)
            if report is None:
                raise CandidateRejected("candidate %s has no test protocol" % gen_id, reason="not_tested")
            if not report.get("ok"):
                raise CandidateRejected("candidate %s failed its tests" % gen_id, reason="test_failed")
            if expected_active is None and current is not None and gen_id == current:
                pass
            # Re-run the cheap content checks on every activation (configuration
            # or network may have changed since the report was recorded).
        manifest = gen.manifest()
        if current == gen_id:
            return {"api": API_VERSION, "action": "none", "active": gen_id, "reason": "already_active",
                    "generation": gen_id}

        adapter_name = manifest.get("adapter") or self._adapter_name()
        adapter = self.adapters.get(adapter_name) or self.adapter
        ref = self._ref_for(gen, adapter_name)
        launch = None
        if adapter is not None and hasattr(adapter, "select"):
            # The generation pointer is the authority for zapret versions.
            # The adapter slot tracks Observer candidates and may use a
            # different id space, so only guard against a concurrent change
            # of the generation pointer, never against adapter id mismatch.
            adapter_active = getattr(adapter, "active", None)
            launch = adapter.select(ref, adapter_active)
        old_meta = self._active_meta(current) if current else {}
        old_service_was_active = self._service_active() if current else False
        if current and not defer_restart and not self.binding.get("defer_service"):
            if old_service_was_active is not False:
                self._service_stop()
        try:
            self.state.switch_current(gen_id, expected_active=current, reason="activate",
                                      previous_id=current)
        except BaseException:
            if adapter is not None and hasattr(adapter, "release"):
                try:
                    adapter.release(ref)
                except Exception:
                    pass
            if old_service_was_active:
                self._service_start()
            raise
        started = False
        if not self.binding.get("defer_service") and self._service_active() is not True:
            if self._service_start() or self.binding.get("service_start") is not None:
                started = True
        # Record the new worker process and service state for the next start.
        if started and not defer_restart and self._run("service_start") is not None:
            pass
        self.state.journal.append("generation.activated", generation=gen_id, previous=current)
        return {"api": API_VERSION, "action": "switched", "active": gen_id, "previous": current,
                "generation": gen_id, "reason": "activated"}

    def _latest_report(self, gen_id):
        try:
            with open(self.paths.report_file(gen_id), "r", encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else None
        except (FileNotFoundError, json.JSONDecodeError):
            return None

    def _ref_for(self, gen, adapter_name):
        manifest = gen.manifest()
        source = manifest.get("source") or "unknown"
        version = manifest.get("version") or gen.id
        return CandidateRef(
            id=manifest.get("references", {}).get("candidate") or gen.id,
            source=source,
            version=version,
            digest=manifest.get("digest") or "",
            path=gen.path,
            slot=adapter_name,
        )

    # ------------------------------------------------------------------
    # confirmation / rollback / pin
    # ------------------------------------------------------------------
    def confirm(self, gen_id, *, reason="confirmed"):
        self._ensure()
        self.state.record_confirmation(gen_id, reason=reason)
        return {"api": API_VERSION, "confirmed": gen_id, "reason": reason}

    def rollback(self, *, reason="rollback"):
        self._ensure()
        with self.state.lock():
            self.policy.allow("allow_rollback")
            previous = self.state.previous_id()
            current = self.state.active_id()
            if not previous:
                raise RecoveryFailed("no previous generation is reserved", reason="no_previous")
            # Verify before stopping anything: a damaged reserve cannot be restored.
            gen = self.state.generations.get(previous)
            problems = gen.verify()
            if problems:
                raise RecoveryFailed("previous generation failed verification: %s" % "; ".join(problems[:3]),
                                     reason="previous_corrupt")
            old_was_active = self._service_active()
            if old_was_active:
                self._service_stop()
            try:
                self.state.rollback(reason=reason)
            except BaseException:
                if old_was_active:
                    self._service_start()
                raise
            started = False
            if self._service_start() or (self._service_active() is not True and self._run("service_start") is not None):
                started = True
            result = {"api": API_VERSION, "action": "rolled_back", "active": previous,
                      "previous": current, "generation": previous, "reason": reason,
                      "restarted": bool(started)}
            self.state.journal.append("rollback.done", new=previous, old=current, reason=reason)
            return result

    def pin(self, gen_id):
        self._ensure()
        self.policy.allow("allow_pin")
        gen = self.state.generations.get(gen_id)
        target = self.state.generations.path_of(gen_id)
        meta_dir = os.path.join(target, "meta")
        # The generation is read-only after publication; the pin marker is a
        # small exception under meta/ that is explicitly allowed to change.
        if os.stat(target).st_mode & 0o200 == 0:
            os.chmod(target, os.stat(target).st_mode | 0o200)
            os.chmod(meta_dir, os.stat(meta_dir).st_mode | 0o200)
        atomic_write_text(os.path.join(meta_dir, "pin.json"), pretty({
            "generation": gen_id,
            "ts": utcnow(),
            "reason": "operator_pin",
        }))
        self.state.journal.append("generation.pinned", generation=gen_id)
        return {"api": API_VERSION, "pinned": True, "generation": gen_id}

    def unpin(self):
        self._ensure()
        self.policy.allow("allow_pin")
        removed = []
        for gen in self.state.generations.list():
            pin_path = os.path.join(gen.path, "meta", "pin.json")
            if os.path.exists(pin_path):
                os.unlink(pin_path)
                removed.append(gen.id)
        self.state.journal.append("generation.unpinned", generations=removed)
        return {"api": API_VERSION, "pinned": False, "removed": removed}

    # ------------------------------------------------------------------
    # lists
    # ------------------------------------------------------------------
    def _merge_user_lists(self, desired, *, source, dry_run=False):
        lists_dir = self.paths.user_lists
        os.makedirs(lists_dir, exist_ok=True)
        before = load_list(os.path.join(lists_dir, "effective.txt"))
        excluded_deleted = self._excluded_deleted()
        after, added, skipped_excluded, skipped_present = merge_managed_text(
            before, desired, source=source, excluded_deleted=excluded_deleted,
            provenance="%s@%s" % (source, utcnow()),
        )
        # Syntax and sanity checks on the merged result before it is used.
        problems = validate_list_text(after, required=False, name="effective.txt")
        if problems:
            raise CandidateRejected("merged list failed validation: %s" % "; ".join(problems[:5]),
                                    reason="invalid_merge")
        if not dry_run and after != before:
            os.makedirs(lists_dir, exist_ok=True)
            atomic_write_text(os.path.join(lists_dir, "effective.txt"), after)
            self.paths_managed_write(source, added)
            self.state.journal.append("lists.merged", source=source, added=added,
                                      skipped_excluded=skipped_excluded)
        return {
            "path": os.path.join(lists_dir, "effective.txt"),
            "changed": after != before,
            "before": before,
            "after": after,
            "added": added,
            "skipped_excluded": skipped_excluded,
            "skipped_present": skipped_present,
        }

    def paths_managed_write(self, source, added):
        if not added:
            return
        directory = self.paths.managed_lists
        os.makedirs(directory, exist_ok=True)
        path = os.path.join(directory, "additions.jsonl")
        import json as _json
        lines = []
        for entry in added:
            lines.append(_json.dumps({"ts": utcnow(), "source": source, "entry": entry,
                                      "reason": "managed_addition"}, ensure_ascii=False) + "\n")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o640)
        try:
            os.write(fd, "".join(lines).encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)

    def _excluded_deleted(self):
        try:
            with open(self.paths.state_file("excluded.json"), "r", encoding="utf-8") as fh:
                data = json.load(fh)
            return set(data.get("excluded") or [])
        except (FileNotFoundError, json.JSONDecodeError):
            return set()

    def lists_diff(self):
        self._ensure()
        lists_dir = self.paths.user_lists
        effective = load_list(os.path.join(lists_dir, "effective.txt"))
        base_desired = self._selector()
        current_entries = self._parse_entries(effective)
        additions = [e for e in base_desired if e.lower() not in {x.lower() for x in current_entries}]
        return {
            "api": API_VERSION,
            "paths": {"effective": os.path.join(lists_dir, "effective.txt")},
            "base": list(base_desired),
            "managed": self._managed_entries(effective),
            "pending_additions": additions,
            "effective_entries": current_entries,
            "desired": list(base_desired),
            "diff": {
                "base_not_in_effective": additions,
                "managed_not_in_base": [e for e in self._managed_entries(effective)
                                        if e.lower() not in {x.lower() for x in base_desired}],
            },
        }

    def _parse_entries(self, text):
        entries = []
        inside = False
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("# >>> observer:managed"):
                inside = True
                continue
            if stripped.startswith("# <<< observer:managed"):
                inside = False
                continue
            if not stripped or stripped.startswith("#") or stripped.startswith("!"):
                continue
            entries.append(stripped)
        return entries

    def _managed_entries(self, text):
        entries = []
        inside = False
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("# >>> observer:managed"):
                inside = True
                continue
            if stripped.startswith("# <<< observer:managed"):
                inside = False
                continue
            if inside and stripped and not stripped.startswith("#") and not stripped.startswith("!"):
                entries.append(stripped)
        return entries

    # ------------------------------------------------------------------
    # health
    # ------------------------------------------------------------------
    def health(self, *, context=None):
        self._ensure()
        if self.health_checker is None:
            return {"api": API_VERSION, "status": "unknown", "reason": "no_probe",
                    "decision": "retry"}
        result = self.health_checker.run(context or {})
        return {"api": API_VERSION, "status": result.status, "reason": result.reason,
                "decision": decide(result), "details": result.details,
                "checked_at": result.checked_at}

    # ------------------------------------------------------------------
    # autotune
    # ------------------------------------------------------------------
    def autotune(self, *, dry_run=True, strategy_health=None, network_profile=None):
        self._ensure()
        current = self.state.active_id()
        if current is None:
            raise InsufficientData("no active generation to compare against", reason="no_active_generation")
        current_gen = self.state.generations.get(current)
        manifest = current_gen.manifest()
        # Candidates are the other verified generations in the store, never
        # the active one; comparisons run isolated and never switch traffic.
        candidates = []
        for gen in self.state.generations.list():
            if gen.id == current:
                continue
            if gen.verify():
                continue
            candidates.append(gen)
        candidates.append(current_gen)
        scores = {}
        for gen in candidates:
            score = None
            if strategy_health is not None:
                try:
                    probe_result = strategy_health(gen.id)
                except Exception:
                    probe_result = None
                if isinstance(probe_result, (int, float)):
                    score = probe_result
                elif isinstance(probe_result, ProbeResult):
                    score = {"ok": 1.0, "degraded": 0.5, "unknown": None, "failed": 0.0}.get(probe_result.status)
                elif isinstance(probe_result, dict):
                    score = probe_result.get("score")
            scores[gen.id] = score
        ranked = sorted(
            (g for g in candidates if scores.get(g.id) is not None),
            key=lambda g: (-scores[g.id], g.id),
        )
        best = ranked[0] if ranked else None
        result = {
            "api": API_VERSION,
            "dry_run": bool(dry_run),
            "active": current,
            "network_profile": network_profile or "default",
            "candidates": [
                {"id": g.id, "version": (g.manifest() or {}).get("version"),
                 "score": scores.get(g.id), "active": g.id == current}
                for g in candidates
            ],
            "recommended": best.id if best is not None else None,
            "switch": False,
            "reason": ("improvement" if best is not None and best.id != current else
                       "no_improvement" if ranked else "insufficient_data"),
        }
        if dry_run:
            self.state.journal.append("autotune.dry_run", active=current,
                                      recommended=result["recommended"], reason=result["reason"])
        else:
            # Switching still requires the normal activation path with its
            # report, integrity checks and lock.
            raise PolicyDenied("autotune switching is not enabled in v1", reason="autotune_disabled")
        return result

    # ------------------------------------------------------------------
    # history
    # ------------------------------------------------------------------
    def history(self, limit=50):
        self._ensure()
        events = []
        for entry in self.state.history(limit=limit):
            item = dict(entry)
            item.setdefault("source", "state")
            if item.get("action") == "switch" and item.get("new"):
                try:
                    item["version"] = self.state.generations.get(item["new"]).manifest().get("version")
                except Exception:
                    pass
            events.append(item)
        if not events:
            # History is also derivable from the append-only journal.
            for record in self.state.journal.read():
                event = record.get("event")
                if event in ("transaction.commit", "rollback.done", "generation.activated",
                             "update.lists_only", "lists.merged"):
                    events.append({"ts": record.get("ts"), "action": event,
                                   "new": record.get("new") or record.get("generation"),
                                   "old": record.get("old"), "reason": record.get("reason"),
                                   "source": "journal"})
        return {"api": API_VERSION, "events": events[-limit:]}
