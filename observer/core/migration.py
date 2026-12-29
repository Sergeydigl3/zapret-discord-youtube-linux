"""Trial migration of a legacy zapret-discord-youtube-linux installation.

This module implements the *import* half of the trial migration described in
TASK.md section 7.  It is deliberately read-only with respect to the legacy
installation and never executes legacy configuration:

* ``plan_migration(source)`` inspects ``source`` (the directory that holds
  ``conf.env``) and returns a JSON-serialisable plan: detected configuration,
  the list and strategy files, the init service definition, the report about
  legacy ``gamefilter*`` fields, and warnings/problems.
* ``export_migration(source, destination)`` writes a new, self-contained
  snapshot under a *new* ``destination`` directory: a parsed JSON config,
  copies of the user lists and strategies, the imported service definition,
  the migration report and a manifest with SHA-256 hashes.

Guarantees enforced here:

* no legacy file is ever modified (``export_migration`` only reads from
  ``source``);
* ``conf.env`` is parsed line by line with a strict allow-list of keys and
  values - it is never sourced or evaluated by a shell;
* every source path component is checked with ``lstat`` and a file that is a
  symbolic link, FIFO, device, socket, hard link or resolves outside the
  source root is rejected before anything is read or copied;
* the destination must be a brand-new directory (or an empty directory); it
  is staged under a sibling temp name, fsynced and published with one
  ``rename``, so a failure never leaves a half-written destination and never
  replaces an existing one;
* no network, no package manager, no ``sudo`` and no system mutation.

The caller (CLI, wired separately) is expected to turn the returned dict into
``--json`` output and map :class:`~observer.core.errors.InvalidRequest` to the
Observer exit code 2.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import tempfile

from .errors import InvalidRequest, RecoveryFailed
from .util import fsync_dir, pretty, sha256_file, utcnow

MIGRATION_API_VERSION = 1

#: Files the legacy adapter writes next to ``conf.env`` and that are read-only
#: inputs for the migration.  Base lists from the strategy repository are
#: intentionally not copied: the Observer replaces the base as a whole.
LEGACY_USER_LIST_FILES = (
    "ipset-exclude-user.txt",
    "list-general-user.txt",
    "list-exclude-user.txt",
)

#: Legacy service names (src/lib/constants.sh).
LEGACY_SERVICE_NAME = "zapret_discord_youtube"

#: Init backends shipped by the legacy adapter.  The first existing file wins.
LEGACY_SERVICE_CANDIDATES = (
    ("systemd", "/etc/systemd/system/zapret_discord_youtube.service"),
    ("openrc", "/etc/init.d/zapret_discord_youtube"),
    ("runit", "/etc/sv/zapret_discord_youtube/run"),
    ("dinit", "/etc/dinit.d/zapret_discord_youtube"),
    ("s6", "/etc/s6/service/zapret_discord_youtube/run"),
)

#: Extra service paths looked up *relative to source* (useful when the legacy
#: tree is copied into a test fixture or a backup directory).
LEGACY_SERVICE_RELATIVE = (
    ("systemd", "etc/systemd/system/zapret_discord_youtube.service"),
    ("openrc", "etc/init.d/zapret_discord_youtube"),
    ("runit", "etc/sv/zapret_discord_youtube/run"),
    ("dinit", "etc/dinit.d/zapret_discord_youtube"),
    ("s6", "etc/s6/service/zapret_discord_youtube/run"),
)

_CONFIG_KEYS = ("interface", "gamefiltertcp", "gamefilterudp", "strategy", "firewall_backend")
_REQUIRED_CONFIG_KEYS = ("interface", "gamefiltertcp", "gamefilterudp", "strategy")
_BOOL_VALUES = ("true", "false")
_INTERFACE_RE = re.compile(r"^[A-Za-z0-9_.:@+-]{1,64}$")
_FIREWALL_BACKENDS = ("auto", "nftables", "iptables")
_STRATEGY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.bat$")
_MAX_CONFIG_BYTES = 64 * 1024
_MAX_FILE_BYTES = 16 * 1024 * 1024


def _api():
    return MIGRATION_API_VERSION


# ---------------------------------------------------------------------------
# Path safety helpers
# ---------------------------------------------------------------------------

def _within(base, candidate):
    base = os.path.abspath(base)
    candidate = os.path.abspath(candidate)
    return candidate == base or candidate.startswith(base + os.sep)


def _ensure_plain_path(root, relative, *, want_dir=False):
    """Reject symlinks and path escapes along *relative* below *root*.

    Returns the absolute path.  The final component is inspected with
    ``lstat``: a symlink is always refused (even if it resolves inside the
    tree), and a hard link with more than one name is refused as well.
    """
    if not isinstance(relative, str) or not relative:
        raise InvalidRequest("empty relative path", reason="unsafe_source_path")
    parts = relative.replace(os.sep, "/").split("/")
    for part in parts:
        if part in ("", ".", ".."):
            raise InvalidRequest("unsafe path component in %r" % (relative,), reason="unsafe_source_path")
    current = os.path.abspath(root)
    for index, part in enumerate(parts):
        current = os.path.join(current, part)
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            return current
        except OSError as exc:
            raise InvalidRequest("cannot inspect %s: %s" % (current, exc), reason="unsafe_source_path")
        if stat.S_ISLNK(st.st_mode):
            raise InvalidRequest("symlink is not allowed in migration source: %s" % relative,
                                 reason="symlink_rejected")
        is_last = index == len(parts) - 1
        if not is_last and not stat.S_ISDIR(st.st_mode):
            raise InvalidRequest("source path is not a directory: %s" % relative, reason="unsafe_source_path")
        if is_last:
            if want_dir:
                if not stat.S_ISDIR(st.st_mode):
                    raise InvalidRequest("source path is not a directory: %s" % relative, reason="unsafe_source_path")
            else:
                if not stat.S_ISREG(st.st_mode):
                    raise InvalidRequest("source path is not a regular file: %s" % relative,
                                         reason="unsafe_source_path")
                if st.st_nlink > 1:
                    raise InvalidRequest("hard-linked file is not allowed in migration source: %s" % relative,
                                         reason="hardlink_rejected")
    return current


def _check_root(source):
    if not isinstance(source, (str, os.PathLike)) or not str(source):
        raise InvalidRequest("source directory is required", reason="missing_source")
    raw = os.fspath(source)
    if os.path.islink(raw):
        raise InvalidRequest("source directory must not be a symlink", reason="symlink_rejected")
    root = os.path.abspath(raw)
    try:
        st = os.lstat(root)
    except FileNotFoundError:
        raise InvalidRequest("source directory does not exist: %s" % root, reason="source_missing")
    except OSError as exc:
        raise InvalidRequest("cannot inspect source directory: %s" % exc, reason="source_missing")
    if not stat.S_ISDIR(st.st_mode):
        raise InvalidRequest("source is not a directory: %s" % root, reason="source_not_directory")
    return root


def _read_regular_no_root(path, *, limit=_MAX_FILE_BYTES):
    """Read a regular file with lstat checks; never follows a symlink."""
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode):
        raise InvalidRequest("symlink is not allowed: %s" % path, reason="symlink_rejected")
    if not stat.S_ISREG(st.st_mode):
        raise InvalidRequest("not a regular file: %s" % path, reason="unsafe_source_path")
    if st.st_nlink > 1:
        raise InvalidRequest("hard-linked file is not allowed: %s" % path, reason="hardlink_rejected")
    if st.st_size > limit:
        raise InvalidRequest("file is too large: %s" % path, reason="source_too_large")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        chunks = []
        remaining = limit + 1
        while remaining > 0:
            block = os.read(fd, min(65536, remaining))
            if not block:
                break
            chunks.append(block)
            remaining -= len(block)
        data = b"".join(chunks)
    finally:
        os.close(fd)
    if len(data) > limit:
        raise InvalidRequest("file is too large: %s" % path, reason="source_too_large")
    return data


def _read_small_regular(root, relative, *, limit=_MAX_FILE_BYTES):
    path = _ensure_plain_path(root, relative)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        raise
    if not stat.S_ISREG(st.st_mode):
        raise InvalidRequest("source path is not a regular file: %s" % relative, reason="unsafe_source_path")
    if st.st_size > limit:
        raise InvalidRequest("source file is too large: %s" % relative, reason="source_too_large")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        chunks = []
        remaining = limit + 1
        while remaining > 0:
            block = os.read(fd, min(65536, remaining))
            if not block:
                break
            chunks.append(block)
            remaining -= len(block)
        data = b"".join(chunks)
    finally:
        os.close(fd)
    if len(data) > limit:
        raise InvalidRequest("source file is too large: %s" % relative, reason="source_too_large")
    return data


# ---------------------------------------------------------------------------
# Configuration parser (never executes conf.env)
# ---------------------------------------------------------------------------

def _parse_conf(text):
    """Parse a legacy ``conf.env`` without shell semantics.

    Only ``key=value`` lines from a small allow-list are accepted.  Anything
    that looks like shell code, command substitution, redirection or a path is
    reported as an error and never evaluated.
    """
    values = {}
    errors = []
    ignored = []
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            errors.append({"line": lineno, "message": "not a key=value line"})
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if key not in _CONFIG_KEYS:
            ignored.append({"line": lineno, "key": key})
            continue
        if key in values:
            errors.append({"line": lineno, "message": "duplicate key: %s" % key})
            continue
        if not value:
            errors.append({"line": lineno, "message": "empty value for %s" % key})
            continue
        if any(ch in value for ch in "\n\r\0"):
            errors.append({"line": lineno, "message": "control character in %s" % key})
            continue
        values[key] = value
    return values, errors, ignored


def _validate_config(values):
    problems = []
    warnings = []
    for key in _REQUIRED_CONFIG_KEYS:
        if key not in values:
            problems.append("missing required field: %s" % key)
    interface = values.get("interface")
    if interface is not None:
        if interface == "any":
            warnings.append("interface=any applies to all interfaces; prefer a concrete interface in the Observer")
        elif not _INTERFACE_RE.match(interface):
            problems.append("invalid interface value: %r" % interface)
    for key in ("gamefiltertcp", "gamefilterudp"):
        value = values.get(key)
        if value is not None and value not in _BOOL_VALUES:
            problems.append("%s must be true or false, got %r" % (key, value))
    strategy = values.get("strategy")
    if strategy is not None and not _STRATEGY_RE.match(strategy):
        problems.append("invalid strategy value: %r" % strategy)
    backend = values.get("firewall_backend")
    if backend is not None and backend not in _FIREWALL_BACKENDS:
        problems.append("invalid firewall_backend value: %r" % backend)
    return problems, warnings


def _normalised_config(values):
    interface = values.get("interface", "any")
    backend = values.get("firewall_backend", "auto")
    return {
        "interface": interface,
        "gamefiltertcp": values.get("gamefiltertcp") == "true",
        "gamefilterudp": values.get("gamefilterudp") == "true",
        "strategy": values.get("strategy"),
        "firewall_backend": backend,
    }


# ---------------------------------------------------------------------------
# List / strategy discovery
# ---------------------------------------------------------------------------

def _sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def _describe_user_lists(root):
    lists = []
    warnings = []
    lists_dir = os.path.join(root, "user-lists")
    try:
        lst = os.lstat(lists_dir)
    except FileNotFoundError:
        return lists, warnings
    except OSError as exc:
        return lists, ["cannot inspect user-lists: %s" % exc]
    if stat.S_ISLNK(lst.st_mode):
        warnings.append("user-lists is a symlink and was ignored")
        return lists, warnings
    if not stat.S_ISDIR(lst.st_mode):
        warnings.append("user-lists is not a directory and was ignored")
        return lists, warnings
    names = []
    for name in LEGACY_USER_LIST_FILES:
        path = os.path.join(lists_dir, name)
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(st.st_mode):
            warnings.append("skipped symlinked user list: %s" % name)
            continue
        if not stat.S_ISREG(st.st_mode):
            warnings.append("skipped non-regular user list: %s" % name)
            continue
        if st.st_nlink > 1:
            warnings.append("skipped hard-linked user list: %s" % name)
            continue
        names.append(name)
    for name in names:
        data = _read_small_regular(root, "user-lists/" + name)
        entries = []
        for raw in data.decode("utf-8", "replace").splitlines():
            entry = raw.strip()
            if entry and not entry.startswith("#"):
                entries.append(entry)
        lists.append({
            "name": name,
            "relative_path": "user-lists/" + name,
            "bytes": len(data),
            "sha256": _sha256_bytes(data),
            "entries": entries,
            "entry_count": len(entries),
        })
    return lists, warnings


def _describe_strategies(root, selected, *, all_bats=False):
    strategies = []
    warnings = []
    chosen = None
    for folder in ("custom-strategies", "zapret-latest"):
        dir_path = os.path.join(root, folder)
        try:
            st = os.lstat(dir_path)
        except FileNotFoundError:
            continue
        except OSError as exc:
            warnings.append("cannot inspect %s: %s" % (folder, exc))
            continue
        if stat.S_ISLNK(st.st_mode):
            warnings.append("%s is a symlink and was ignored" % folder)
            continue
        if not stat.S_ISDIR(st.st_mode):
            continue
        for name in sorted(os.listdir(dir_path)):
            if not name.endswith(".bat"):
                continue
            if folder == "zapret-latest" and not all_bats:
                if not (name.startswith("general") or name.startswith("discord")):
                    continue
            rel = folder + "/" + name
            path = os.path.join(dir_path, name)
            try:
                fst = os.lstat(path)
            except OSError:
                continue
            if stat.S_ISLNK(fst.st_mode):
                warnings.append("skipped symlinked strategy: %s" % rel)
                continue
            if not stat.S_ISREG(fst.st_mode) or fst.st_nlink > 1:
                warnings.append("skipped non-regular strategy: %s" % rel)
                continue
            if fst.st_size > _MAX_FILE_BYTES:
                warnings.append("skipped oversized strategy: %s" % rel)
                continue
            data = _read_small_regular(root, rel)
            entry = {
                "name": name,
                "relative_path": rel,
                "folder": folder,
                "bytes": len(data),
                "sha256": _sha256_bytes(data),
            }
            strategies.append(entry)
            if name == selected and folder == "custom-strategies":
                chosen = entry
    if selected and chosen is None:
        for entry in strategies:
            if entry["name"] == selected:
                chosen = entry
                break
    if selected and chosen is None:
        warnings.append("selected strategy %r was not found in custom-strategies or zapret-latest" % selected)
    return strategies, chosen, warnings


def _describe_service(root, *, include_system=False):
    # Relative paths first: they make a copied legacy tree self-contained and
    # keep tests off the host paths.  Absolute system paths are checked only
    # when include_system is requested by the caller.
    candidates = list(LEGACY_SERVICE_RELATIVE)
    for backend, path in LEGACY_SERVICE_CANDIDATES:
        candidates.append((backend, path))
    for backend, path in candidates:
        if os.path.isabs(path):
            if not include_system:
                continue
            full = path
            rel = None
        else:
            full = os.path.join(root, path)
            rel = path
        try:
            st = os.lstat(full)
        except FileNotFoundError:
            continue
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            continue
        if st.st_nlink > 1:
            continue
        if st.st_size > _MAX_FILE_BYTES:
            continue
        try:
            if rel:
                data = _read_small_regular(root, rel)
            else:
                data = _read_regular_no_root(full)
        except (OSError, InvalidRequest):
            continue
        if len(data) > _MAX_FILE_BYTES:
            continue
        return {
            "backend": backend,
            "name": LEGACY_SERVICE_NAME,
            "path": full,
            "relative_path": rel,
            "bytes": len(data),
            "sha256": _sha256_bytes(data),
            "exec_start": _extract_exec_start(data),
        }
    return None


def _extract_exec_start(data):
    for line in data.decode("utf-8", "replace").splitlines():
        stripped = line.strip()
        if stripped.startswith("ExecStart=") or stripped.startswith("command="):
            return stripped.split("=", 1)[1].strip() or None
    return None


# ---------------------------------------------------------------------------
# Report helpers
# ---------------------------------------------------------------------------

def _gamefilter_report(config, selected_strategy, strategies):
    legacy = {
        "gamefiltertcp": config.get("gamefiltertcp") if config else None,
        "gamefilterudp": config.get("gamefilterudp") if config else None,
        "gamefiltertcp_raw": None,
        "gamefilterudp_raw": None,
    }
    return {
        "legacy_fields": legacy,
        "new_fields": {
            "gamefilter_tcp": config.get("gamefiltertcp") if config else None,
            "gamefilter_udp": config.get("gamefilterudp") if config else None,
            "ports_tcp": "1024-65535" if config and config.get("gamefiltertcp") else "12",
            "ports_udp": "1024-65535" if config and config.get("gamefilterudp") else "12",
        },
        "note": ("gamefiltertcp/gamefilterudp map to the new TCP/UDP filter switches; "
                 "the port ranges above mirror GAME_FILTER_PORTS / GAME_FILTER_OFF_PORTS "
                 "from src/lib/constants.sh.  The operator must confirm the mapping before activation."),
        "selected_strategy": selected_strategy,
        "strategy_has_gamefilter": bool(selected_strategy and selected_strategy.get("gamefilter")),
    }


def _strategy_gamefilter_markers(root, selected):
    if not selected:
        return False
    try:
        data = _read_small_regular(root, selected["relative_path"])
    except (OSError, InvalidRequest):
        return False
    text = data.decode("utf-8", "replace")
    return any(marker in text for marker in ("%GameFilter%", "%GameFilterTCP%", "%GameFilterUDP%"))


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def plan_migration(source, *, include_system=False, all_bats=False):
    """Inspect a legacy installation without modifying or executing it.

    Returns a JSON-serialisable dict with ``api``, ``ok``, ``source``, the
    parsed configuration, the normalised config, discovered lists/strategies,
    the imported service definition, the gamefilter report, warnings and
    problems.  Raises :class:`InvalidRequest` for an unsafe or missing source.
    """
    root = _check_root(source)
    conf_path = os.path.join(root, "conf.env")
    conf_present = False
    config = {}
    parse_errors = []
    ignored = []
    warnings = []
    problems = []
    try:
        cst = os.lstat(conf_path)
    except FileNotFoundError:
        cst = None
    except OSError as exc:
        raise InvalidRequest("cannot inspect conf.env: %s" % exc, reason="unsafe_source_path")
    if cst is not None:
        conf_present = True
        if stat.S_ISLNK(cst.st_mode):
            raise InvalidRequest("conf.env must not be a symlink", reason="symlink_rejected")
        if not stat.S_ISREG(cst.st_mode):
            raise InvalidRequest("conf.env is not a regular file", reason="unsafe_source_path")
        if cst.st_nlink > 1:
            raise InvalidRequest("conf.env must not be hard-linked", reason="hardlink_rejected")
        if cst.st_size > _MAX_CONFIG_BYTES:
            raise InvalidRequest("conf.env is too large", reason="source_too_large")
        data = _read_small_regular(root, "conf.env", limit=_MAX_CONFIG_BYTES)
        config, parse_errors, ignored = _parse_conf(data.decode("utf-8", "replace"))
        if parse_errors:
            problems.extend("conf.env line %s: %s" % (e["line"], e["message"]) for e in parse_errors)
        validation_problems, validation_warnings = _validate_config(config)
        problems.extend(validation_problems)
        warnings.extend(validation_warnings)
    else:
        problems.append("conf.env is missing in source")

    lists, list_warnings = _describe_user_lists(root)
    warnings.extend(list_warnings)
    strategies, selected, strategy_warnings = _describe_strategies(root, config.get("strategy"), all_bats=all_bats)
    warnings.extend(strategy_warnings)
    service = _describe_service(root, include_system=include_system)
    if service is None:
        warnings.append("legacy service definition was not found; no unit will be imported")
    normalised = _normalised_config(config) if config else None
    if selected is not None:
        selected = dict(selected)
        selected["gamefilter"] = _strategy_gamefilter_markers(root, selected)
    report = _gamefilter_report(normalised, selected, strategies)
    if config.get("strategy") and not selected:
        warnings.append("configured strategy file is absent from the source tree")
    if normalised and normalised.get("strategy") and selected and normalised["strategy"] != selected["name"]:
        warnings.append("configured strategy %r does not match imported file %r"
                        % (normalised["strategy"], selected["name"]))
    return {
        "api": _api(),
        "ok": not problems,
        "source": root,
        "read_only": True,
        "executed": False,
        "conf": {
            "present": conf_present,
            "path": conf_path,
            "values": config,
            "ignored_keys": ignored,
            "parse_errors": parse_errors,
        },
        "config": normalised,
        "strategies": strategies,
        "selected_strategy": selected,
        "lists": lists,
        "service": service,
        "gamefilter": report,
        "warnings": warnings,
        "problems": problems,
    }


def _check_destination(source_root, destination):
    if not isinstance(destination, (str, os.PathLike)) or not str(destination):
        raise InvalidRequest("destination directory is required", reason="missing_destination")
    raw = os.fspath(destination)
    dest = os.path.abspath(raw)
    if dest == os.path.sep:
        raise InvalidRequest("refusing to use / as destination", reason="unsafe_destination")
    if _within(source_root, dest):
        raise InvalidRequest("destination must be outside the migration source", reason="destination_inside_source")
    # Resolve the parent through realpath and refuse symlinked components so a
    # crafted destination path cannot redirect the export into the source or
    # over an unrelated tree.
    parent = os.path.dirname(dest) or os.path.sep
    parent_real = os.path.realpath(parent)
    if _within(source_root, parent_real):
        raise InvalidRequest("destination parent resolves inside the migration source",
                             reason="destination_inside_source")
    if not os.path.isdir(parent_real):
        raise InvalidRequest("destination parent directory does not exist: %s" % parent,
                             reason="destination_parent_missing")
    if os.path.islink(dest):
        raise InvalidRequest("destination must not be a symlink", reason="symlink_rejected")
    if os.path.lexists(dest):
        if not os.path.isdir(dest):
            raise InvalidRequest("destination exists and is not a directory: %s" % dest,
                                 reason="destination_exists")
        if os.listdir(dest):
            raise InvalidRequest("destination directory is not empty: %s" % dest,
                                 reason="destination_not_empty")
    return dest


def _write_bytes(path, data, *, mode=0o644):
    with open(path, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.chmod(path, mode)


def _copy_tree_files(root, plan, stage):
    written = []
    for entry in plan["lists"]:
        rel = entry["relative_path"]
        data = _read_small_regular(root, rel)
        target = os.path.join(stage, rel)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        _write_bytes(target, data)
        written.append({"path": rel, "sha256": _sha256_bytes(data), "bytes": len(data)})
    for entry in plan["strategies"]:
        rel = entry["relative_path"]
        data = _read_small_regular(root, rel)
        target = os.path.join(stage, rel)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        _write_bytes(target, data)
        written.append({"path": rel, "sha256": _sha256_bytes(data), "bytes": len(data)})
    return written


def export_migration(source, destination):
    """Export a parsed, self-contained snapshot of a legacy install.

    ``source`` is only read.  ``destination`` must be a new directory (or an
    existing empty one); the export is staged in a sibling temp directory,
    fsynced and published with a single ``rename``.  Returns a JSON-serialisable
    dict including the plan, the written file list and the manifest digest.
    """
    plan = plan_migration(source)
    if plan["problems"]:
        raise InvalidRequest("migration plan has problems: %s" % "; ".join(plan["problems"][:3]),
                             reason="migration_plan_invalid")
    root = plan["source"]
    dest = _check_destination(root, destination)
    parent = os.path.dirname(dest) or os.path.sep
    stage = tempfile.mkdtemp(prefix=".migration-export-", dir=parent)
    try:
        written = _copy_tree_files(root, plan, stage)
        config_payload = {
            "api": _api(),
            "migrated_from": root,
            "migrated_at": utcnow(),
            "config": plan["config"],
            "gamefilter": plan["gamefilter"],
            "selected_strategy": plan["selected_strategy"],
            "legacy_conf": plan["conf"]["values"],
        }
        os.makedirs(os.path.join(stage, "config"), exist_ok=True)
        _write_bytes(os.path.join(stage, "config", "config.json"), pretty(config_payload).encode("utf-8"))
        written.append({"path": "config/config.json",
                        "sha256": sha256_file(os.path.join(stage, "config", "config.json")),
                        "bytes": os.path.getsize(os.path.join(stage, "config", "config.json"))})
        if plan["service"] is not None:
            svc = plan["service"]
            if svc.get("relative_path"):
                data = _read_small_regular(root, svc["relative_path"])
            else:
                data = _read_regular_no_root(svc["path"])
            target = os.path.join(stage, "service", "legacy-" + svc["backend"] + ".unit")
            os.makedirs(os.path.dirname(target), exist_ok=True)
            _write_bytes(target, data)
            written.append({"path": "service/legacy-" + svc["backend"] + ".unit",
                            "sha256": _sha256_bytes(data), "bytes": len(data)})
        report = {
            "api": _api(),
            "generated_at": utcnow(),
            "source": root,
            "plan": plan,
            "files": written,
            "notes": [
                "The legacy tree was only read; it was not modified.",
                "conf.env was parsed, never sourced or executed.",
                "Base lists from zapret-latest/lists are not copied; the Observer replaces the base.",
                "Review the gamefilter mapping and run candidate test before activation.",
            ],
        }
        os.makedirs(os.path.join(stage, "report"), exist_ok=True)
        _write_bytes(os.path.join(stage, "report", "migration.json"), pretty(report).encode("utf-8"))
        written.append({"path": "report/migration.json",
                        "sha256": sha256_file(os.path.join(stage, "report", "migration.json")),
                        "bytes": os.path.getsize(os.path.join(stage, "report", "migration.json"))})
        manifest = {
            "api": _api(),
            "kind": "legacy-migration-export",
            "source": root,
            "created_at": utcnow(),
            "files": sorted(written, key=lambda item: item["path"]),
        }
        manifest_text = pretty(manifest)
        _write_bytes(os.path.join(stage, "manifest.json"), manifest_text.encode("utf-8"))
        digest = _sha256_bytes(manifest_text.encode("utf-8"))
        # Verify staged hashes before publishing.
        for entry in manifest["files"]:
            actual = sha256_file(os.path.join(stage, entry["path"]))
            if actual != entry["sha256"]:
                raise RecoveryFailed("staged file failed verification: %s" % entry["path"],
                                     reason="export_verification_failed")
        for dirpath, dirnames, _filenames in os.walk(stage):
            for name in dirnames:
                os.chmod(os.path.join(dirpath, name), 0o755)
        os.chmod(stage, 0o755)
        fsync_dir(stage)
        if os.path.lexists(dest):
            # Existing empty directory: replace it atomically only if still empty.
            if os.listdir(dest):
                raise InvalidRequest("destination became non-empty", reason="destination_not_empty")
            os.rmdir(dest)
        os.rename(stage, dest)
        fsync_dir(parent)
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    return {
        "api": _api(),
        "ok": True,
        "source": root,
        "destination": dest,
        "files": manifest["files"],
        "manifest": {"path": "manifest.json", "sha256": digest, "bytes": len(manifest_text)},
        "plan": plan,
        "warnings": list(plan["warnings"]),
        "read_only": True,
    }


__all__ = [
    "MIGRATION_API_VERSION",
    "LEGACY_SERVICE_NAME",
    "LEGACY_USER_LIST_FILES",
    "plan_migration",
    "export_migration",
]
