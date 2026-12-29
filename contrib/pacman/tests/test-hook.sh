#!/usr/bin/env bash
# Test the libalpm hook body: it must only notify (never call systemctl or
# touch zapret.service / observer pointers), and must be non-fatal.
set -uo pipefail
HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd -- "$HERE/.." && pwd)"
HOOK="$ROOT_DIR/zapret-observer-pacman.hook.sh"
NOTIFY="$ROOT_DIR/zapret-observer-adapter/notify.sh"

PASS=0 FAIL=0
pass() { PASS=$((PASS+1)); printf 'ok   - %s\n' "$1"; }
fail() { FAIL=$((FAIL+1)); printf 'FAIL - %s\n' "$1"; }

TMP="$(mktemp -d "${TMPDIR:-/tmp}/zapret-hook-test.XXXXXX")"
trap 'rm -rf -- "$TMP"' EXIT
export ZAPRET_OBSERVER_STATE_DIR="$TMP/state"
export ZAPRET_OBSERVER_NOTIFY="$NOTIFY"
export ZAPRET_OBSERVER_STATE="$TMP/state"

# 1) hook body does not reference systemctl / zapret.service outside comments
if grep -vE '^[[:space:]]*#' "$HOOK" | grep -qE 'systemctl|zapret\.service|/var/lib/zapret/(current|previous)'; then
    fail "hook body must only notify"
else
    pass "hook body only notifies"
fi

# 2) Install / Upgrade / Remove each queue a notification and exit 0
for op in Install Upgrade Remove; do
    rm -rf "$ZAPRET_OBSERVER_STATE_DIR"
    "$HOOK" "$op" "1.0.0" >/dev/null 2>&1; rc=$?
    if [[ "$rc" -eq 0 ]]; then pass "hook $op exits 0"; else fail "hook $op exits 0 (got $rc)"; fi
    n="$(ls -1 "$ZAPRET_OBSERVER_STATE_DIR/notifications"/*.json 2>/dev/null | wc -l | tr -d ' ')"
    if [[ "$n" -eq 1 ]]; then pass "hook $op queued 1 notification"; else fail "hook $op queued $n notifications"; fi
done

# 3) notification reason mapping
rm -rf "$ZAPRET_OBSERVER_STATE_DIR"
"$HOOK" Upgrade "2.0.0" >/dev/null 2>&1
r="$(python3 -c 'import json,glob; print(json.load(open(glob.glob("'"$ZAPRET_OBSERVER_STATE_DIR"'/notifications/*.json")[0]))["reason"])')"
[[ "$r" == "upgrade" ]] && pass "Upgrade maps to reason upgrade" || fail "Upgrade reason = $r"
rm -rf "$ZAPRET_OBSERVER_STATE_DIR"
"$HOOK" Install "1.0.0" >/dev/null 2>&1
r="$(python3 -c 'import json,glob; print(json.load(open(glob.glob("'"$ZAPRET_OBSERVER_STATE_DIR"'/notifications/*.json")[0]))["reason"])')"
[[ "$r" == "install" ]] && pass "Install maps to reason install" || fail "Install reason = $r"

# 4) missing notifier is non-fatal
rm -rf "$ZAPRET_OBSERVER_STATE_DIR"
ZAPRET_OBSERVER_NOTIFY="/nonexistent/notify.sh" "$HOOK" Install "1.0.0" >/dev/null 2>&1; rc=$?
[[ "$rc" -eq 0 ]] && pass "missing notifier still exits 0" || fail "missing notifier exit $rc"

# 5) no non-working placeholder units are shipped
for dead in zapret-observer-launcher.service zapret-observer-launcher.socket; do
    if [[ -e "$ROOT_DIR/$dead" ]]; then fail "placeholder unit still shipped: $dead"; else pass "placeholder unit removed: $dead"; fi
done
if grep -vE '^[[:space:]]*#' "$ROOT_DIR/PKGBUILD" | grep -q 'launcher\.\(service\|socket\)'; then
    fail "PKGBUILD still installs the placeholder launcher unit"
else
    pass "PKGBUILD installs no placeholder launcher unit"
fi
# every shipped unit has a real ExecStart that names a shipped helper
for unit in "$ROOT_DIR"/*.service; do
    [[ -f "$unit" ]] || continue
    exe="$(sed -n 's/^ExecStart=//p' "$unit" | head -n1)"
    if [[ -z "$exe" ]]; then fail "unit without ExecStart: ${unit##*/}"; continue; fi
    script="${exe%% *}"
    base="$(basename "$script")"
    if [[ "$base" == wake.sh || "$base" == notify.sh || "$base" == adapter.sh || "$base" == adapter.py ]]; then
        pass "unit ExecStart names a shipped helper: ${unit##*/} -> $base"
    else
        fail "unit ExecStart names an unknown helper: ${unit##*/} -> $script"
    fi
done

# 6) wake.sh: signs a verified launcher pid, ignores anything else
WAKE="$ROOT_DIR/zapret-observer-adapter/wake.sh"
WS="$(mktemp -d "${TMPDIR:-/tmp}/zapret-wake-test.XXXXXX")"
export ZAPRET_OBSERVER_STATE_DIR="$WS/state"
mkdir -p "$ZAPRET_OBSERVER_STATE_DIR"
# test helper process whose cmdline contains zapret-observer + launcher
cat > "$WS/zapret-observer-launcher-fake.py" <<'PY'
import signal, sys, time
def stop(*_): sys.exit(0)
signal.signal(signal.SIGUSR1, stop)
print("ready", flush=True)
while True: time.sleep(1)
PY
python3 "$WS/zapret-observer-launcher-fake.py" > "$WS/ready" 2>&1 &
LPID=$!
sleep 0.5
printf '%s\n' "$LPID" > "$ZAPRET_OBSERVER_STATE_DIR/launcher.pid"
"$WAKE" >/dev/null 2>"$WS/wake.err"; rc=$?
if [[ "$rc" -eq 0 ]]; then pass "wake.sh exit 0 with verified launcher"; else fail "wake.sh exit $rc"; fi
sleep 0.4
if kill -0 "$LPID" 2>/dev/null; then
    fail "wake.sh did not signal verified launcher"
    kill "$LPID" 2>/dev/null || true
else
    pass "wake.sh signalled verified launcher (SIGUSR1)"
fi
# a non-launcher pid is not signalled
sleep 60 & SPID=$!
printf '%s\n' "$SPID" > "$ZAPRET_OBSERVER_STATE_DIR/launcher.pid"
"$WAKE" >/dev/null 2>"$WS/wake2.err"; rc=$?
if [[ "$rc" -eq 0 ]]; then pass "wake.sh exit 0 for non-launcher pid"; else fail "wake.sh exit $rc for non-launcher"; fi
if kill -0 "$SPID" 2>/dev/null; then pass "wake.sh ignores a non-launcher pid"; else fail "wake.sh signalled a non-launcher pid"; fi
kill "$SPID" 2>/dev/null || true
# no pid file is harmless
rm -f "$ZAPRET_OBSERVER_STATE_DIR/launcher.pid"
"$WAKE" >/dev/null 2>&1; rc=$?
if [[ "$rc" -eq 0 ]]; then pass "wake.sh exit 0 with no launcher pid"; else fail "wake.sh exit $rc with no pid"; fi
rm -rf -- "$WS"
export ZAPRET_OBSERVER_STATE_DIR="$TMP/state"

printf '\n%d passed, %d failed\n' "$PASS" "$FAIL"
[[ "$FAIL" -eq 0 ]]