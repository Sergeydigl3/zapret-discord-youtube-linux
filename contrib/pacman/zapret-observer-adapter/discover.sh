#!/usr/bin/env bash
# zapret-observer -- pacman adapter, delivery contract wrapper (discover) (Observer v1).
#
# Contract: discover() -> CandidateRef, retain(ref), prepare(ref) -> LaunchRef,
#           select(ref, expectedActive), restore(previous), release(ref).
#
# The implementation lives in adapter.py next to this file.  This wrapper
# exists so the launcher may call a stable shell entry point; it execs Python
# with the same arguments and passes through the Observer v1 exit codes
# (0 ok, 2 bad request, 3 busy, 4 policy, 5 no data, 6 rejected, 7 recovery).
#
# Exit codes are produced by adapter.py; this script never interprets them.
set -u
here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
exec python3 "$here/adapter.py" "$@"
