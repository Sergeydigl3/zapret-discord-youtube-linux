#!/usr/bin/env python3
"""Observer v1 CLI entry point.

Works from a checkout without installation:

    /tmp/zapret-linux-upstream/observer/cli/observer.py status --json
    PYTHONPATH=/tmp/zapret-linux-upstream python3 -m observer.cli.main status --json
"""

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
# When executed as a script, Python puts the script directory first on
# sys.path. That directory contains ``observer.py``, which would shadow the
# ``observer`` package, so drop it and add the checkout root instead.
sys.path[:] = [p for p in sys.path
               if os.path.abspath(p or os.getcwd()) != _HERE]
_REPO_ROOT = os.path.dirname(os.path.dirname(_HERE))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from observer.cli.main import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
