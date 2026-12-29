"""Generation model and immutable snapshot builder.

A generation is a self-contained snapshot of engine, launcher adapter,
strategies, parameters and effective lists. It is built in a staging
directory and published into ``generations/<id>`` with a single rename, then
made read-only. Nothing in a published generation is ever modified.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil

from .errors import CandidateRejected, IntegrityError, InvalidRequest, NotFound
from .hashing import compare_tree, hash_tree, manifest_digest, validate_manifest_hashes
from .util import atomic_write_text, fsync_dir, pretty, sha256_file, utcnow

GEN_ID_RE = re.compile(r"^gen-[0-9a-f]{16}$")
ALLOWED_GEN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,63}$")

GENERATION_LAYOUT = (
    "bin",
    "adapter",
    "strategies",
    "config",
    "lists",
    "meta",
)

# A snapshot is only useful when these parts are present; a lists-only copy
# that copied only ``lists/`` would silently lose engine, adapter, strategy
# and parameters.  ``adapter/`` may legitimately be empty when the source has
# no adapter files, so only the directory is required.
REQUIRED_DIRS = ("bin", "adapter", "strategies", "config", "lists", "meta")
REQUIRED_FILES = (
    "strategies/strategy.bat",
    "config/params.json",
    "lists/effective.txt",
    "lists/base.txt",
)


def normalize_gen_id(value):
    if not isinstance(value, str) or not ALLOWED_GEN_ID.match(value):
        raise InvalidRequest("invalid generation id: %r" % (value,), reason="invalid_generation_id")
    return value


def make_gen_id(parts):
    """Deterministic content-addressed id from source, version and content hashes."""
    material = json.dumps(parts, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "gen-" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


def _tree_digest(tree):
    material = json.dumps(tree, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


class Generation:
    """Read-only view over ``generations/<id>``."""

    def __init__(self, path):
        self.path = os.path.abspath(path)
        self.id = os.path.basename(self.path)

    # -- manifest --------------------------------------------------------
    @property
    def manifest_path(self):
        return os.path.join(self.path, "manifest.json")

    def manifest(self):
        try:
            with open(self.manifest_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except FileNotFoundError:
            raise IntegrityError("generation %s has no manifest" % self.id, reason="missing_manifest")
        except (OSError, json.JSONDecodeError) as exc:
            raise IntegrityError("generation %s manifest is unreadable: %s" % (self.id, exc), reason="corrupt_manifest")
        if not isinstance(data, dict):
            raise IntegrityError("generation %s manifest is not an object" % self.id, reason="corrupt_manifest")
        return data

    def exists(self):
        return os.path.isdir(self.path) and os.path.isfile(self.manifest_path)

    # -- content ---------------------------------------------------------
    def path_for(self, *parts):
        candidate = os.path.abspath(os.path.join(self.path, *parts))
        if candidate != self.path and not candidate.startswith(self.path + os.sep):
            raise IntegrityError("path escapes generation: %r" % (candidate,))
        return candidate

    def file_sha256(self, relative):
        return sha256_file(self.path_for(relative))

    # -- verification ----------------------------------------------------
    def verify(self):
        """Check the manifest self-digest and every recorded file hash.

        Returns a list of problems; an empty list means content is intact.
        """
        manifest = self.manifest()
        problems = []
        stored = manifest.get("digest")
        if not isinstance(stored, str) or stored != manifest_digest(manifest):
            problems.append("manifest digest mismatch")
        files = manifest.get("files")
        if not isinstance(files, list) or not files:
            problems.append("manifest has no files")
            return problems
        for entry in files:
            if not isinstance(entry, dict) or "path" not in entry:
                problems.append("malformed manifest file entry")
                continue
            rel = entry["path"]
            if rel.startswith("/") or ".." in rel.split("/"):
                problems.append("manifest path escapes generation: %s" % rel)
                continue
            full = os.path.join(self.path, rel)
            if not os.path.isfile(full):
                problems.append("missing file: %s" % rel)
                continue
            actual = sha256_file(full)
            if actual != entry.get("sha256"):
                problems.append("hash mismatch: %s" % rel)
        tree = manifest.get("tree")
        if isinstance(tree, dict):
            # The tree only covers operator-controlled subdirectories; meta and
            # manifest.json itself live next to the files and are checked above.
            for problem in compare_tree(self.path, tree):
                problems.append("tree: " + problem)
        return problems

    def require_valid(self):
        problems = self.verify()
        if problems:
            raise IntegrityError(
                "generation %s failed integrity check: %s" % (self.id, "; ".join(problems[:5])),
                reason="integrity_error",
            )
        return True

    def is_readonly(self):
        """True when no entry below the generation is writable by its owner."""
        for dirpath, dirnames, filenames in os.walk(self.path):
            for name in [""] + dirnames + filenames:
                target = os.path.join(dirpath, name) if name else dirpath
                if os.path.islink(target):
                    continue
                if os.stat(target).st_mode & 0o222:
                    return False
        return True

    def missing_parts(self):
        """Return a list of required layout parts absent from the snapshot.

        The generation must be self-contained: engine binaries, launcher
        adapter, strategy, parameters and effective lists all live inside it.
        """
        missing = []
        for name in REQUIRED_DIRS:
            if not os.path.isdir(os.path.join(self.path, name)):
                missing.append(name + "/")
        for rel in REQUIRED_FILES:
            if not os.path.isfile(os.path.join(self.path, rel)):
                missing.append(rel)
        return missing

    def is_complete(self):
        return not self.missing_parts()

    def read_meta_json(self, name):
        path = os.path.join(self.path, "meta", name)
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else None
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return None

    def read_pinned(self):
        """Pin state lives outside the snapshot (``state/pins``)."""
        return self.read_meta_json("pin.json")  # legacy location, no longer written

    def to_dict(self):
        try:
            manifest = self.manifest()
        except IntegrityError as exc:
            return {"id": self.id, "path": self.path, "error": exc.message}
        return {
            "id": self.id,
            "path": self.path,
            "version": manifest.get("version"),
            "source": manifest.get("source"),
            "created_at": manifest.get("created_at"),
            "digest": manifest.get("digest"),
        }


def _set_readonly(root):
    for dirpath, dirnames, filenames in os.walk(root, topdown=False):
        for name in filenames:
            full = os.path.join(dirpath, name)
            if not os.path.islink(full):
                mode = os.stat(full).st_mode & 0o777
                os.chmod(full, mode & ~0o222)
        for name in dirnames:
            full = os.path.join(dirpath, name)
            if not os.path.islink(full):
                mode = os.stat(full).st_mode & 0o777
                os.chmod(full, mode & ~0o222)
    mode = os.stat(root).st_mode & 0o777
    os.chmod(root, mode & ~0o222)


def _set_writable(root):
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames:
            full = os.path.join(dirpath, name)
            if not os.path.islink(full):
                mode = os.stat(full).st_mode & 0o777
                os.chmod(full, mode | 0o200)
        for name in filenames:
            full = os.path.join(dirpath, name)
            if not os.path.islink(full):
                mode = os.stat(full).st_mode & 0o777
                os.chmod(full, mode | 0o200)
    mode = os.stat(root).st_mode & 0o777
    os.chmod(root, mode | 0o200)


class Candidate:
    """In-memory description of what the operator asked to stage."""

    def __init__(self, *, source, version, engine_version=None, strategy_format=None,
                 list_format=None, config_format=None):
        if not isinstance(source, str) or not source:
            raise InvalidRequest("candidate source is required", reason="invalid_source")
        if not isinstance(version, str) or not version:
            raise InvalidRequest("candidate version is required", reason="invalid_version")
        self.source = source
        self.version = version
        self.engine_version = engine_version or version
        self.strategy_format = strategy_format or "1"
        self.list_format = list_format or "1"
        self.config_format = config_format or "1"

    def manifest_stub(self):
        return {
            "engine": {"version": self.engine_version},
            "compatibility": {
                "strategy_format": self.strategy_format,
                "list_format": self.list_format,
                "config_format": self.config_format,
            },
        }


class GenerationStore:
    """Builds, publishes, verifies and removes immutable generations."""

    def __init__(self, paths, journal):
        self.paths = paths
        self.journal = journal

    # -- paths -----------------------------------------------------------
    @property
    def root(self):
        return self.paths.generations

    def path_of(self, gen_id):
        return os.path.join(self.root, normalize_gen_id(gen_id))

    def exists(self, gen_id):
        return os.path.isdir(self.path_of(gen_id))

    def build(self, gen_id, populate):
        """Create a staging directory, call ``populate(dir)``, publish it."""
        gen_id = normalize_gen_id(gen_id)
        target = self.path_of(gen_id)
        if os.path.exists(target):
            raise CandidateRejected("generation %s already exists" % gen_id, reason="duplicate_generation")
        os.makedirs(self.root, exist_ok=True)
        staging_dir = os.path.join(self.paths.staging, "gen-" + gen_id + "-" + os.urandom(4).hex())
        os.makedirs(staging_dir, exist_ok=False)
        try:
            populate(staging_dir)
            os.rename(staging_dir, target)
            fsync_dir(self.root)
        except BaseException:
            shutil.rmtree(staging_dir, ignore_errors=True)
            raise
        return Generation(target)

    def publish(self, gen_id, staging_dir, manifest_extra=None):
        """Finalize a fully populated staging directory as a generation.

        The manifest is written last, then hashes are computed and embedded,
        the tree is sealed read-only, and the directory is renamed into place.
        """
        gen_id = normalize_gen_id(gen_id)
        target = self.path_of(gen_id)
        if os.path.exists(target):
            raise CandidateRejected("generation %s already exists" % gen_id, reason="duplicate_generation")
        manifest = dict(manifest_extra or {})
        manifest.setdefault("api", 1)
        manifest["id"] = gen_id
        manifest.setdefault("created_at", utcnow())

        # Compute hashes of every file that was placed in the staging tree.
        files = []
        for dirpath, dirnames, filenames in os.walk(staging_dir):
            dirnames.sort()
            filenames.sort()
            for name in filenames:
                full = os.path.join(dirpath, name)
                rel = os.path.relpath(full, staging_dir).replace(os.sep, "/")
                if rel == "manifest.json":
                    continue
                if os.path.islink(full):
                    files.append({"path": rel, "type": "symlink", "target": os.readlink(full)})
                else:
                    files.append({
                        "path": rel,
                        "type": "file",
                        "sha256": sha256_file(full),
                        "size": os.stat(full).st_size,
                    })
        manifest["files"] = files
        tree = hash_tree(staging_dir)
        tree.pop("manifest.json", None)
        manifest["tree"] = tree
        manifest["tree_digest"] = _tree_digest(tree)
        manifest["digest"] = manifest_digest(manifest)

        # Validate our own manifest before publishing.
        problems = validate_manifest_hashes(manifest)
        if problems:
            raise IntegrityError("refusing to publish invalid manifest: %s" % "; ".join(problems))
        atomic_write_text(os.path.join(staging_dir, "manifest.json"), pretty(manifest))
        # Rename while the staging directory is still writable: some
        # filesystems (overlayfs) refuse rename(2) on a directory whose mode
        # lacks owner-write. Sealing happens on the final target path.
        os.replace(staging_dir, target)
        fsync_dir(self.root)
        _set_readonly(target)
        self.journal.append("generation.published", generation=gen_id, digest=manifest["digest"])
        return Generation(target)

    def get(self, gen_id):
        gen = Generation(self.path_of(gen_id))
        if not gen.exists():
            raise NotFound("unknown generation: %s" % gen_id)
        return gen

    def list(self):
        try:
            names = sorted(os.listdir(self.root))
        except FileNotFoundError:
            return []
        result = []
        for name in names:
            if GENERATION_LAYOUT[0] and name.startswith("."):
                continue
            if not ALLOWED_GEN_ID.match(name):
                continue
            path = os.path.join(self.root, name)
            if os.path.isdir(path):
                result.append(Generation(path))
        return result

    def remove(self, gen_id, *, protected=()):
        """Delete a generation that is neither active nor reserved."""
        gen_id = normalize_gen_id(gen_id)
        if gen_id in protected:
            raise CandidateRejected("refusing to remove protected generation %s" % gen_id, reason="protected_generation")
        path = self.path_of(gen_id)
        if not os.path.isdir(path):
            raise NotFound("unknown generation: %s" % gen_id)
        _set_writable(path)
        shutil.rmtree(path)
        fsync_dir(self.root)
        self.journal.append("generation.removed", generation=gen_id)

    def verify(self, gen_id):
        gen = self.get(gen_id)
        return gen.verify()

    def check_complete(self, gen_id):
        gen = self.get(gen_id)
        return gen.missing_parts()

    # -- pin state lives outside the immutable snapshot ------------------
    def pin_file(self, gen_id):
        return os.path.join(self.paths.state, "pins", normalize_gen_id(gen_id) + ".json")

    def read_pin(self, gen_id):
        try:
            with open(self.pin_file(gen_id), "r", encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else None
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return None

    def list_pins(self):
        directory = os.path.join(self.paths.state, "pins")
        result = []
        try:
            names = sorted(os.listdir(directory))
        except FileNotFoundError:
            return result
        for name in names:
            if not name.endswith(".json"):
                continue
            gen_id = name[:-5]
            if ALLOWED_GEN_ID.match(gen_id):
                data = self.read_pin(gen_id)
                if data is not None:
                    result.append({"generation": gen_id, "ts": data.get("ts"),
                                   "reason": data.get("reason")})
        return result

    def write_pin(self, gen_id, reason="operator_pin"):
        gen_id = normalize_gen_id(gen_id)
        directory = os.path.join(self.paths.state, "pins")
        os.makedirs(directory, exist_ok=True)
        record = {"generation": gen_id, "ts": utcnow(), "reason": reason}
        atomic_write_text(self.pin_file(gen_id), pretty(record))
        return record

    def remove_pin(self, gen_id):
        gen_id = normalize_gen_id(gen_id)
        try:
            os.unlink(self.pin_file(gen_id))
            return True
        except FileNotFoundError:
            return False
