#!/usr/bin/env bash
# =============================================================================
# Observer v1 CI harness.
#
# Runs the observer test suite with the system CPython (stdlib only, no pytest,
# no root, no network, no systemd):
#   1. observer/tests/test_core*.py       (core unit tests, if present)
#   2. observer/tests/test_integration*.py (this harness)
#   3. CLI smoke test on an isolated state root
#   4. contrib adapter tests, when present (sandboxed by each script)
#
# Usage:
#   ci/observer.sh                 run everything
#   ci/observer.sh --unit-only     skip integration and contrib tests
#   ci/observer.sh --no-contrib    skip contrib adapter tests
#   ci/observer.sh -v              verbose unittest output
#   CI_OBSERVER_PYTHON=python3.11 ci/observer.sh
# =============================================================================
set -uo pipefail

BASE_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$BASE_DIR" || exit 1

PYTHON="${CI_OBSERVER_PYTHON:-python3}"
if ! command -v "$PYTHON" >/dev/null 2>&1; then
    echo "ci/observer.sh: python3 is required" >&2
    exit 1
fi

UNIT_ONLY=0
RUN_CONTRIB=1
VERBOSE=""
for arg in "$@"; do
    case "$arg" in
        --unit-only) UNIT_ONLY=1 ;;
        --no-contrib) RUN_CONTRIB=0 ;;
        -v|--verbose) VERBOSE="-v" ;;
        -h|--help) sed -n "2,22p" "$0"; exit 0 ;;
        *) echo "ci/observer.sh: unknown argument: $arg" >&2; exit 2 ;;
    esac
done

# Never touch the host state store: every test creates its own temp root.
export PYTHONPATH="$BASE_DIR${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONDONTWRITEBYTECODE=1

TMP_CI="$(mktemp -d "${TMPDIR:-/tmp}/zapret-observer-ci.XXXXXX")" || exit 1
cleanup() { rm -rf -- "$TMP_CI"; }
trap cleanup EXIT
export OBSERVER_STATE_ROOT="$TMP_CI/var-lib-zapret"
export OBSERVER_CONFIG_ROOT="$TMP_CI/etc-zapret"
export OBSERVER_CACHE_ROOT="$TMP_CI/var-cache-zapret"
export OBSERVER_RUN_ROOT="$TMP_CI/run-zapret"
export OBSERVER_NO_SERVICE=1

FAILED=0
run_step() {
    local name="$1"; shift
    echo
    echo "==> $name"
    if "$@"; then
        echo "--- PASS: $name"
    else
        echo "--- FAIL: $name" >&2
        FAILED=1
    fi
}

run_unittest() {
    local label="$1"; shift
    "$PYTHON" -W error::ResourceWarning -m unittest $VERBOSE "$@" 2>&1
}

# --- 1. core unit tests (owned by core; optional if not landed yet) ----------
CORE_TESTS=()
for f in observer/tests/test_core*.py; do
    if [[ -f "$f" ]]; then
        mod="${f%.py}"
        mod="${mod//\//.}"
        CORE_TESTS+=("$mod")
    fi
done
if (( ${#CORE_TESTS[@]} > 0 )); then
    run_step "core unit tests (${CORE_TESTS[*]})" run_unittest "core" "${CORE_TESTS[@]}"
else
    echo "==> core unit tests: none found (observer/tests/test_core*.py)"
fi

# --- 2. integration harness --------------------------------------------------
INTEGRATION_MODULES=(
    observer.tests.test_integration_lifecycle
    observer.tests.test_integration_lists_health_adapter
    observer.tests.test_integration_cli
    observer.tests.test_integration_engine_flow
)
if (( UNIT_ONLY == 1 )); then
    echo "==> integration tests skipped (--unit-only)"
else
    run_step "integration tests" run_unittest "integration" "${INTEGRATION_MODULES[@]}"
fi

# --- 3. CLI smoke: documented contract on an isolated root -------------------
cli_smoke() {
    if (( UNIT_ONLY == 1 )); then
        echo "skipped"
        return 0
    fi
    local out rc
    out="$("$PYTHON" -m observer.cli.main status --json 2>"$TMP_CI/cli.err")"
    rc=$?
    if [[ $rc -ne 0 ]]; then
        echo "status --json exited $rc: $(cat "$TMP_CI/cli.err")"
        return 1
    fi
    # stdout must be exactly one JSON object; diagnostics belong on stderr.
    "$PYTHON" - "$out" <<'PY'
import json, sys
payload = json.loads(sys.argv[1])
assert payload["api"] == 1, payload
for key in ("adapter", "observer", "zapret", "health", "reason"):
    assert key in payload, key
for key in ("active", "confirmed", "previous", "worker", "rules"):
    assert key in payload["zapret"], key
print("status --json ok:", payload["api"], payload["health"], payload["reason"])
PY
    out="$("$PYTHON" observer/cli/observer.py status --json 2>"$TMP_CI/cli2.err")"
    rc=$?
    if [[ $rc -ne 0 ]]; then
        echo "script entrypoint status --json exited $rc: $(cat "$TMP_CI/cli2.err")"
        return 1
    fi
    "$PYTHON" - "$out" <<'PY'
import json, sys
payload = json.loads(sys.argv[1])
assert payload["api"] == 1, payload
print("observer/cli/observer.py status --json ok")
PY
    # A busy lock makes a mutating command exit 3 with a JSON error object.
    "$PYTHON" - <<'PY'
import json, os, subprocess, sys
from observer.core.lock import StateLock
from observer.core.paths import Paths
paths = Paths()
os.makedirs(paths.state, exist_ok=True)
with StateLock(paths.lock, blocking=False):
    proc = subprocess.run([sys.executable, "-m", "observer.cli.main", "rollback", "--json"],
                          capture_output=True, text=True)
    assert proc.returncode == 3, (proc.returncode, proc.stdout, proc.stderr)
    payload = json.loads(proc.stdout)
    assert payload.get("reason") == "busy", payload
print("busy lock exit 3 ok")
PY
}
run_step "cli smoke" cli_smoke

# --- 4. contrib adapter tests (each script sandboxes itself) -----------------
if (( UNIT_ONLY == 1 || RUN_CONTRIB == 0 )); then
    echo "==> contrib adapter tests skipped"
else
    CONTRIB_TESTS=()
    while IFS= read -r t; do
        [[ -n "$t" ]] && CONTRIB_TESTS+=("$t")
    done < <(find contrib -maxdepth 4 -path "*/tests/test-*.sh" -type f 2>/dev/null | sort)
    CONTRIB_PY=()
    while IFS= read -r t; do
        [[ -n "$t" ]] && CONTRIB_PY+=("$t")
    done < <(find contrib -maxdepth 4 -path "*/tests/test_*.py" -type f 2>/dev/null | sort)
    if (( ${#CONTRIB_TESTS[@]} == 0 && ${#CONTRIB_PY[@]} == 0 )); then
        echo "==> contrib adapter tests: none found"
    else
        for t in "${CONTRIB_TESTS[@]}"; do
            chmod +x "$t" 2>/dev/null || true
            run_step "contrib: $t" bash "$t"
        done
        for t in "${CONTRIB_PY[@]}"; do
            # Each adapter test script uses its own sandbox root.
            run_step "contrib: $t" "$PYTHON" -W error::ResourceWarning "$t"
        done
    fi
fi

echo
if (( FAILED != 0 )); then
    echo "ci/observer.sh: FAILED" >&2
    exit 1
fi
echo "ci/observer.sh: OK"