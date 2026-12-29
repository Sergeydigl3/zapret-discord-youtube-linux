"""Production CLI bindings for delivery adapters and service observation.

The package manager supplies Observer candidates; zapret generations remain
owned by the Observer state store.  Missing package-manager integrations
must not silently enable a fake adapter in production.
"""
from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError("cannot load adapter: %s" % path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _candidate_paths():
    root = os.environ.get("OBSERVER_ADAPTER_ROOT")
    if root:
        yield "portage", os.path.join(root, "portage", "adapter.py"), "Adapter"
        yield "pacman", os.path.join(root, "pacman", "adapter.py"), "PacmanAdapter"
        yield "nix", os.path.join(root, "nix", "adapter.py"), "NixAdapter"
        return
    repo = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    yield "portage", os.path.join(repo, "contrib", "portage", "net-misc", "zapret-observer", "files", "adapter.py"), "Adapter"
    yield "pacman", os.path.join(repo, "contrib", "pacman", "zapret-observer-adapter", "adapter.py"), "PacmanAdapter"
    yield "nix", os.path.join(repo, "contrib", "nix", "zapret-observer-adapter", "adapter.py"), "NixAdapter"


def get_adapters(paths):
    """Return configured adapters; only explicitly selected or installed ones."""
    requested = [x.strip() for x in os.environ.get("OBSERVER_ADAPTERS", "").split(",") if x.strip()]
    if requested:
        wanted = set(requested)
    else:
        wanted = set()
    adapters = {}
    for name, path, cls_name in _candidate_paths():
        if wanted and name not in wanted:
            continue
        if not os.path.isfile(path):
            continue
        try:
            mod = _load(path, "observer_adapter_" + name)
            cls = getattr(mod, cls_name, None)
            if cls is not None:
                adapters[name] = cls()
        except Exception:
            continue
    return adapters


def _run(*argv, timeout=15):
    try:
        return subprocess.run(list(argv), capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None


def get_binding(paths):
    """Optional system bindings; absent commands leave health unknown."""
    binding = {}
    systemctl = shutil.which("systemctl")
    if systemctl:
        def active():
            p = _run(systemctl, "is-active", "--quiet", "zapret_discord_youtube")
            return bool(p and p.returncode == 0)
        def start():
            return bool(_run(systemctl, "start", "zapret_discord_youtube"))
        def stop():
            return bool(_run(systemctl, "stop", "zapret_discord_youtube"))
        binding.update(service_active=active, service_start=start, service_stop=stop)
    if os.environ.get("OBSERVER_NO_SERVICE"):
        binding.clear()
    return binding
