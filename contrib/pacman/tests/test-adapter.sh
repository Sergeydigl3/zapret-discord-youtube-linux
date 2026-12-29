#!/usr/bin/env bash
# Tests for the pacman delivery adapter (Observer v1).  Runs entirely in a
# sandboxed $HOME root; never touches real /var/lib/zapret, systemd or pacman.
#
# Usage: tests/test-adapter.sh
set -uo pipefail

HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd -- "$HERE/.." && pwd)"
ADAPTER="$ROOT_DIR/zapret-observer-adapter/adapter.sh"
ADAPTER_PY="$ROOT_DIR/zapret-observer-adapter/adapter.py"
NOTIFY="$ROOT_DIR/zapret-observer-adapter/notify.sh"
MAKE_MANIFEST="$ROOT_DIR/payload/make-manifest.sh"

PASS=0 FAIL=0
pass() { PASS=$((PASS+1)); printf 'ok   - %s\n' "$1"; }
fail() { FAIL=$((FAIL+1)); printf 'FAIL - %s\n' "$1"; [[ -n "${2:-}" ]] && printf '       %s\n' "$2"; }
assert_eq() { if [[ "$2" == "$3" ]]; then pass "$1"; else fail "$1" "expected '$3', got '$2'"; fi; }
assert_exit() { if [[ "$2" == "$3" ]]; then pass "$1"; else fail "$1" "expected exit $3, got $2"; fi; }

SANDBOX="$(mktemp -d "${TMPDIR:-/tmp}/zapret-pacman-test.XXXXXX")"
trap 'rm -rf -- "$SANDBOX"' EXIT
export HOME="$SANDBOX/home"
mkdir -p "$HOME"
export ZAPRET_OBSERVER_PACMAN_ROOT="$HOME"
export ZAPRET_OBSERVER_PACKAGE="$HOME/usr/share/zapret-observer"
export ZAPRET_OBSERVER_STATE="$HOME/var/lib/zapret-observer"
export ZAPRET_OBSERVER_STATE_DIR="$HOME/var/lib/zapret-observer"
export ZAPRET_OBSERVER_ETC="$HOME/etc/zapret-observer"
export ZAPRET_OBSERVER_RUN="$HOME/run/zapret-observer"
export ZAPRET_OBSERVER_ZAPRET_STATE="$HOME/var/lib/zapret"
export ZAPRET_OBSERVER_LOCK_TIMEOUT=1
CAND="$ZAPRET_OBSERVER_PACKAGE/candidate"

# ---- build a fake candidate payload -------------------------------------
build_candidate() {
    local id="$1" version="$2" extra="${3:-}"
    local cdir="$CAND/$id"
    rm -rf -- "$cdir"
    mkdir -p "$cdir/files"
    printf 'id=%s\nsource=pacman\nversion=%s\nproto=1\n' "$id" "$version" > "$cdir/files/candidate-metadata"
    printf 'strategy payload %s\n' "$version" > "$cdir/files/strategy.conf"
    if [[ -n "$extra" ]]; then printf '%s\n' "$extra" > "$cdir/files/extra.txt"; fi
    bash "$MAKE_MANIFEST" "$cdir" >/dev/null || return 1
    sha256sum "$cdir/files/strategy.conf" | awk '{print $1}'
}
make_ref_text() {
    local id="$1" hash="$2" mhash="$3" version="$4"
    printf 'id=%s;source=pacman;version=%s;hash=%s;manifest_hash=%s;proto=1;provenance=pacman-package' \
        "$id" "$version" "$hash" "$mhash"
}
manifest_hash() { sha256sum "$CAND/$1/manifest" | awk '{print $1}'; }

# ---- discover ------------------------------------------------------------
build_candidate c1 1.0 >/dev/null
build_candidate c2 1.1 >/dev/null
out="$("$ADAPTER" discover --json)"; rc=$?
assert_exit "discover exit 0" "$rc" 0
assert_eq "discover lists two candidates" "$(printf '%s' "$out" | python3 -c 'import sys,json; d=json.load(sys.stdin); print(d["count"], sorted(x["id"] for x in d["candidates"]))')" "2 ['c1', 'c2']"
assert_eq "discover adapter name" "$(printf '%s' "$out" | python3 -c 'import sys,json; print(json.load(sys.stdin)["adapter"])')" "pacman"

# ---- retain + prepare ----------------------------------------------------
h1="$(sha256sum "$CAND/c1/files/strategy.conf" | awk '{print $1}')"
m1="$(manifest_hash c1)"
ref1="$(make_ref_text c1 "$h1" "$m1" 1.0)"
"$ADAPTER" retain --ref-text "$ref1" >/dev/null; rc=$?
assert_exit "retain c1 exit 0" "$rc" 0
[[ -f "$ZAPRET_OBSERVER_STATE/claims/c1.claim" ]] && pass "retain writes claim" || fail "retain writes claim"
out="$("$ADAPTER" prepare --ref-text "$ref1" --json)"; rc=$?
assert_exit "prepare c1 exit 0" "$rc" 0
assert_eq "prepare returns launch_ref staged dir" "$(printf '%s' "$out" | python3 -c 'import sys,json; d=json.load(sys.stdin); print(d["launch_ref"]["id"], d["launch_ref"]["staged_dir"].endswith("/staging/c1"))')" "c1 True"
[[ -f "$ZAPRET_OBSERVER_STATE/staging/c1/files/strategy.conf" ]] && pass "prepare stages payload copy" || fail "prepare stages payload copy"
# idempotent prepare
out2="$("$ADAPTER" prepare --ref-text "$ref1" --json)"; rc=$?
assert_exit "prepare c1 idempotent" "$rc" 0
assert_eq "prepare idempotent same staged dir" "$(printf '%s' "$out2" | python3 -c 'import sys,json; print(json.load(sys.stdin)["launch_ref"]["staged_dir"])')" "$ZAPRET_OBSERVER_STATE/staging/c1"

# ---- select CAS ----------------------------------------------------------
out="$("$ADAPTER" select --ref-text "$ref1" --expected-active "" --json)"; rc=$?
assert_exit "select c1 with expected empty" "$rc" 0
assert_eq "select action switched" "$(printf '%s' "$out" | python3 -c 'import sys,json; print(json.load(sys.stdin)["action"])')" "switched"
assert_eq "active id c1" "$(cat "$ZAPRET_OBSERVER_STATE/active" | sed -n 's/^id=//p')" "c1"
# wrong expected -> rejected 6
"$ADAPTER" select --ref-text "$ref1" --expected-active "c0" >/dev/null 2>&1; rc=$?
assert_exit "select wrong expected -> 6" "$rc" 6
# same id again with expected c1 -> unchanged
out="$("$ADAPTER" select --ref-text "$ref1" --expected-active "c1" --json)"; rc=$?
assert_exit "select same -> 0" "$rc" 0
assert_eq "select same action unchanged" "$(printf '%s' "$out" | python3 -c 'import sys,json; print(json.load(sys.stdin)["action"])')" "unchanged"

# ---- prepare + select c2, then restore c1 --------------------------------
h2="$(sha256sum "$CAND/c2/files/strategy.conf" | awk '{print $1}')"
m2="$(manifest_hash c2)"
ref2="$(make_ref_text c2 "$h2" "$m2" 1.1)"
"$ADAPTER" retain --ref-text "$ref2" >/dev/null
"$ADAPTER" prepare --ref-text "$ref2" >/dev/null; rc=$?
assert_exit "prepare c2 exit 0" "$rc" 0
"$ADAPTER" select --ref-text "$ref2" --expected-active "c1" >/dev/null; rc=$?
assert_exit "select c2 exit 0" "$rc" 0
assert_eq "active id c2" "$(sed -n 's/^id=//p' "$ZAPRET_OBSERVER_STATE/active")" "c2"
"$ADAPTER" restore --previous c1 >/dev/null; rc=$?
assert_exit "restore c1 exit 0" "$rc" 0
assert_eq "active id restored to c1" "$(sed -n 's/^id=//p' "$ZAPRET_OBSERVER_STATE/active")" "c1"
# release of active is refused
"$ADAPTER" release --ref-text "$ref1" >/dev/null 2>&1; rc=$?
assert_exit "release active refused -> 4" "$rc" 4
# release of inactive c2 works and removes staging
"$ADAPTER" release --ref-text "$ref2" >/dev/null; rc=$?
assert_exit "release c2 exit 0" "$rc" 0
[[ ! -e "$ZAPRET_OBSERVER_STATE/staging/c2" ]] && pass "release removes staging" || fail "release removes staging"

# ---- tamper detection ----------------------------------------------------
printf 'tampered\n' >> "$CAND/c1/files/strategy.conf"
"$ADAPTER" prepare --ref-text "$ref1" >/dev/null 2>&1; rc=$?
assert_exit "tampered payload rejected -> 4" "$rc" 4
# restore original content
printf 'strategy payload 1.0\n' > "$CAND/c1/files/strategy.conf"

# bad manifest hash
bad_ref="$(make_ref_text c1 "$h1" "$(printf 'a%.0s' {1..64})" 1.0)"
"$ADAPTER" retain --ref-text "$bad_ref" >/dev/null 2>&1; rc=$?
assert_exit "bad manifest hash rejected -> 4" "$rc" 4
# bad protocol
bad_proto="$(printf 'id=c1;source=pacman;version=1.0;hash=%s;proto=9' "$h1")"
"$ADAPTER" retain --ref-text "$bad_proto" >/dev/null 2>&1; rc=$?
assert_exit "bad protocol -> 2" "$rc" 2
# path traversal in id
trav="$(printf 'id=../evil;source=pacman;version=1.0;hash=%s;proto=1' "$h1")"
"$ADAPTER" retain --ref-text "$trav" >/dev/null 2>&1; rc=$?
assert_exit "traversal id -> 2" "$rc" 2
# missing ref
"$ADAPTER" prepare --ref-text "id=nope;source=pacman;version=1;hash=$h1;proto=1" >/dev/null 2>&1; rc=$?
assert_exit "missing candidate -> 4" "$rc" 4

# ---- observer pointers untouched ----------------------------------------
[[ ! -e "$ZAPRET_OBSERVER_ZAPRET_STATE/current" && ! -e "$ZAPRET_OBSERVER_ZAPRET_STATE/previous" ]] \
    && pass "adapter never creates /var/lib/zapret/current|previous" \
    || fail "adapter created observer pointers"

# ---- hook notification ---------------------------------------------------
"$NOTIFY" upgrade 1.0.0 >/dev/null 2>&1; rc=$?
assert_exit "notify exit 0" "$rc" 0
n="$(ls -1 "$ZAPRET_OBSERVER_STATE/notifications"/*.json 2>/dev/null | wc -l | tr -d ' ')"
assert_eq "notify wrote one notification" "$n" 1
assert_eq "notification reason upgrade" "$(python3 -c 'import json,glob,sys; print(json.load(open(glob.glob(sys.argv[1])[0]))["reason"])' "$ZAPRET_OBSERVER_STATE/notifications/*.json")" "upgrade"
# notifier never references systemctl / zapret.service
if grep -vE '^[[:space:]]*#' "$NOTIFY" | grep -qE 'systemctl|zapret\.service'; then fail "notifier must not call systemctl or touch zapret.service"; else pass "notifier does not call systemctl/zapret.service"; fi

# ---- policy: package file lists must not include observer pointers ------
PKGBUILD="$ROOT_DIR/PKGBUILD"
# Inspect non-comment lines only: a file list / install / mkdir target that
# names the observer-owned pointers would mean the package owns them.
pkg_paths="$(grep -vE '^[[:space:]]*#' "$PKGBUILD" | grep -oE '/var/lib/zapret/[A-Za-z0-9_-]+')"
if [[ -n "$pkg_paths" ]]; then
    fail "PKGBUILD installs or references observer-owned paths" "$pkg_paths"
else
    pass "PKGBUILD does not own /var/lib/zapret pointers"
fi
# The package file list (package()) must only reference adapter/payload paths.
if grep -vE '^[[:space:]]*#' "$PKGBUILD" | grep -qE 'current|previous|generations'; then
    fail "PKGBUILD file list touches current/previous/generations"
else
    pass "PKGBUILD file list has no current/previous/generations"
fi

# ---- in-process protocol (observer core DeliveryAdapter) ----------------
REPO_ROOT="$(cd -- "$ROOT_DIR/../.." && pwd)"
if PYTHONPATH="$REPO_ROOT" python3 -c 'import observer.core.adapter' 2>/dev/null; then
    proto_out="$(PYTHONPATH="$REPO_ROOT:$ROOT_DIR/zapret-observer-adapter" python3 - <<'PY' 2>&1
import os
import sys
from adapter import PacmanAdapter
from observer.core.adapter import DeliveryAdapter
a = PacmanAdapter()
assert isinstance(a, DeliveryAdapter), "not a DeliveryAdapter"
ref = a.discover()
assert ref is not None and ref.id in ("c1", "c2"), "discover failed: %r" % (ref,)
a.retain(ref)
launch = a.prepare(ref)
assert launch.id == ref.id and launch.path.endswith("/staging/" + ref.id), launch.path
# The CLI tests above left adapter/active pointing at c1; the in-process call
# must pass the current active value as expectedActive (compare-and-swap).
active_before = open(os.path.join(os.environ["ZAPRET_OBSERVER_STATE"], "active")).read().split("id=", 1)[1].split("\n", 1)[0]
a.select(ref, expected_active=active_before)
try:
    a.select(ref, expected_active="wrong")
    raise SystemExit("select should reject")
except Exception as e:
    assert getattr(e, "exit_code", None) == 6, getattr(e, "exit_code", None)
try:
    a.release(ref)
    raise SystemExit("release should refuse active")
except Exception as e:
    assert getattr(e, "exit_code", None) == 4, getattr(e, "exit_code", None)
print("PROTO_OK")
PY
)"
    if [[ "$proto_out" == "PROTO_OK" ]]; then pass "in-process PacmanAdapter satisfies DeliveryAdapter"; else fail "in-process PacmanAdapter protocol" "$proto_out"; fi
else
    pass "observer core not importable; in-process protocol test skipped"
fi

printf '\n%d passed, %d failed\n' "$PASS" "$FAIL"
[[ "$FAIL" -eq 0 ]]