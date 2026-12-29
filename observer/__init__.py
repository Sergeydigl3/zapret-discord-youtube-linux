"""Observer v1 package.

Making ``observer`` a regular package (this file) is what prevents the
CLI script ``observer/cli/observer.py`` from shadowing the package name when
it is run directly: Python then resolves ``observer`` to this package and
``observer.cli`` to ``observer/cli/``.
"""
