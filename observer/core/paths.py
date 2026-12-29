"""Filesystem layout of the Observer state store (TASK.md section 3)."""

from __future__ import annotations

import os

DEFAULT_STATE_ROOT = "/var/lib/zapret"
DEFAULT_CONFIG_ROOT = "/etc/zapret"
DEFAULT_CACHE_ROOT = "/var/cache/zapret"
DEFAULT_RUN_ROOT = "/run/zapret"


class Paths:
    """All Observer-owned locations derived from a single state root.

    Tests construct ``Paths(tmp_path)`` so nothing touches /var/lib/zapret.
    """

    def __init__(self, root=None, *, config_root=None, cache_root=None, run_root=None):
        base = os.environ.get("OBSERVER_STATE_ROOT") or DEFAULT_STATE_ROOT
        self.root = os.path.abspath(os.path.expanduser(root or base))
        cfg = config_root or os.environ.get("OBSERVER_CONFIG_ROOT") or DEFAULT_CONFIG_ROOT
        self.config_root = os.path.abspath(os.path.expanduser(cfg))
        cache = cache_root or os.environ.get("OBSERVER_CACHE_ROOT") or DEFAULT_CACHE_ROOT
        self.cache_root = os.path.abspath(os.path.expanduser(cache))
        run = run_root or os.environ.get("OBSERVER_RUN_ROOT") or DEFAULT_RUN_ROOT
        self.run_root = os.path.abspath(os.path.expanduser(run))
        # Everything the Observer mutates lives directly below one of these.
        self._mutable_roots = (self.root, self.cache_root, self.run_root)

    @property
    def generations(self):
        return os.path.join(self.root, "generations")

    def generation_dir(self, gen_id):
        return os.path.join(self.generations, gen_id)

    @property
    def current(self):
        return os.path.join(self.root, "current")

    @property
    def previous(self):
        return os.path.join(self.root, "previous")

    @property
    def state(self):
        return os.path.join(self.root, "state")

    @property
    def observer_state(self):
        configured = os.environ.get("OBSERVER_LAUNCHER_STATE_ROOT")
        if configured:
            return configured
        if self.root != DEFAULT_STATE_ROOT:
            return os.path.join(self.root, "observer-site")
        return "/var/lib/zapret-observer"

    @property
    def observer_current(self):
        return os.path.join(self.observer_state, "observer-current")

    @property
    def observer_self_file(self):
        return os.path.join(self.observer_state, "self.json")

    @property
    def observer_slots(self):
        return os.path.join(self.observer_state, "slots")

    @property
    def notifications(self):
        return os.path.join(self.observer_state, "notifications")

    def state_file(self, *parts):
        return os.path.join(self.state, *parts)

    @property
    def journal(self):
        return self.state_file("journal.jsonl")

    @property
    def transaction(self):
        return self.state_file("transaction.json")

    @property
    def lock(self):
        return self.state_file("lock")

    @property
    def quarantine(self):
        return self.state_file("quarantine")

    def quarantine_file(self, gen_id):
        return os.path.join(self.quarantine, gen_id + ".json")

    @property
    def reports(self):
        return self.state_file("reports")

    def report_file(self, gen_id):
        return os.path.join(self.reports, gen_id + ".json")

    @property
    def staging(self):
        return os.path.join(self.root, "staging")

    @property
    def managed_lists(self):
        return os.path.join(self.root, "managed-lists")

    @property
    def admins(self):
        return os.path.join(self.root, "admins.json")

    @property
    def history(self):
        return self.state_file("history.json")

    @property
    def health(self):
        return self.state_file("health.json")

    @property
    def autotune(self):
        return self.state_file("autotune.json")

    @property
    def registry(self):
        return os.path.join(self.root, "state", "registry.json")

    @property
    def profiles(self):
        return os.path.join(self.root, "state", "profiles.json")

    @property
    def user_lists(self):
        return os.path.join(self.config_root, "user-lists")

    @property
    def policy_file(self):
        return os.path.join(self.config_root, "observer.json")

    @property
    def sources(self):
        return os.path.join(self.root, "sources")

    def is_inside_mutable(self, path):
        absolute = os.path.abspath(path)
        for root in self._mutable_roots + (self.config_root,):
            if absolute == root or absolute.startswith(root + os.sep):
                return True
        return False

    def ensure_base(self):
        """Create the state skeleton. Only mutable roots are created."""
        for directory in (
            self.root,
            self.generations,
            self.state,
            self.quarantine,
            self.reports,
            self.staging,
            self.managed_lists,
            self.sources,
            self.cache_root,
            self.run_root,
        ):
            os.makedirs(directory, exist_ok=True)
        # Launcher-owned directories (observer_state/notifications/slots) are
        # created by ObserverLauncher._ensure(); the engine must never create
        # or touch the Observer delivery state root.

    def to_dict(self):
        return {
            "root": self.root,
            "config_root": self.config_root,
            "cache_root": self.cache_root,
            "run_root": self.run_root,
        }
