"""Production adapter binding smoke tests; no package-manager installation."""
from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

from observer.cli import _bindings
from observer.core.paths import Paths


class TestProductionBindings(unittest.TestCase):
    def test_adapter_discovery_finds_all_three_from_checkout(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            adapters = _bindings.get_adapters(Paths(tempfile.mkdtemp()))
        self.assertEqual(sorted(adapters), ["nix", "pacman", "portage"])

    def test_explicit_adapter_selection_is_honored(self):
        with mock.patch.dict(os.environ, {"OBSERVER_ADAPTERS": "pacman"}, clear=True):
            adapters = _bindings.get_adapters(Paths(tempfile.mkdtemp()))
        self.assertEqual(sorted(adapters), ["pacman"])

    def test_missing_root_does_not_silently_fall_back_to_fake(self):
        with mock.patch.dict(os.environ, {"OBSERVER_ADAPTER_ROOT": "/nonexistent"}, clear=True):
            adapters = _bindings.get_adapters(Paths(tempfile.mkdtemp()))
        self.assertEqual(adapters, {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
