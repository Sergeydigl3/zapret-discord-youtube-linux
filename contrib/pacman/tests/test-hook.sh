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

# 4) missing notifier is non-fatal
rm -rf "$ZAPRET_OBSERVER_STATE_DIR"
ZAPRET_OBSERVER_NOTIFY="/nonexistent/notify.sh" "$HOOK" Install "1.0.0" >/dev/null 2>&1; rc=$?
[[ "$rc" -eq 0 ]] && pass "missing notifier still exits 0" || fail "missing notifier exit $rc"

printf '\n%d passed, %d failed\n' "$PASS" "$FAIL"
[[ "$FAIL" -eq 0 ]]
