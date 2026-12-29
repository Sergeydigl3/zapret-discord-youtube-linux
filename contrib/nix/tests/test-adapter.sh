#!/usr/bin/env bash
# Tests for the Nix delivery adapter (Observer v1).  Runs entirely in a
# sandboxed $HOME root; never touches the real /nix/store, the system
# profile, /var/lib/zapret or systemd.  A fake 'nix' binary emulates
# `nix profile install` generation links under the dedicated profile.
#
# Usage: tests/test-adapter.sh
set -uo pipefail

HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd -- "$HERE/.." && pwd)"
ADAPTER="$ROOT_DIR/zapret-observer-adapter/adapter.sh"
ADAPTER_PY="$ROOT_DIR/zapret-observer-adapter/adapter.py"

PASS=0 FAIL=0
pass() { PASS=$((PASS+1)); printf 'ok   - %s\n' "$1"; }
fail() { FAIL=$((FAIL+1)); printf 'FAIL - %s\n' "$1"; [[ -n "${2:-}" ]] && printf '       %s\n' "$2"; }
assert_eq() { if [[ "$2" == "$3" ]]; then pass "$1"; else fail "$1" "expected '$3', got '$2'"; fi; }
assert_exit() { if [[ "$2" == "$3" ]]; then pass "$1"; else fail "$1" "expected exit $3, got $2"; fi; }

SANDBOX="$(mktemp -d "${TMPDIR:-/tmp}/zapret-nix-test.XXXXXX")"
trap 'rm -rf -- "$SANDBOX"' EXIT
export HOME="$SANDBOX/home"
mkdir -p "$HOME"
export ZAPRET_OBSERVER_NIX_STATE="$HOME/var/lib/zapret-observer/nix"
export ZAPRET_OBSERVER_NIX_PROFILE="$HOME/var/lib/zapret-observer/nix/profile"
export ZAPRET_OBSERVER_NIX_LOCK_TIMEOUT=1
# Fake store root shaped like /nix/store.
STORE="$HOME/nix/store"
mkdir -p "$STORE"
export ZAPRET_OBSERVER_NIX_STORE_ROOT="$STORE"
export ZAPRET_OBSERVER_NIX_BIN="$SANDBOX/bin/nix"

mkdir -p "$SANDBOX/bin"
cat > "$SANDBOX/bin/nix" <<'FAKE'
#!/usr/bin/env bash
# Minimal fake for the adapter's calls:
#   nix profile install --profile DIR --no-connect PATH
#   nix store add-root LINK --indirect --realise
# Emulates nix profile generation links: DIR/<name>-<n>-link and
# DIR/<name> -> <name>-<n>-link.
set -u
case "${1:-}" in
  profile)
    shift; sub="${1:-}"; shift
    if [[ "$sub" != "install" ]]; then echo "fake nix: unsupported profile subcommand $sub" >&2; exit 1; fi
    profile=""; store_path=""
    while [[ $# -gt 0 ]]; do
      case "$1" in
        --profile) profile="$2"; shift 2 ;;
        --no-connect) shift ;;
        *) store_path="$1"; shift ;;
      esac
    done
    [[ -n "$profile" && -n "$store_path" ]] || { echo "fake nix: usage" >&2; exit 2; }
    [[ -d "$store_path" ]] || { echo "fake nix: store path missing: $store_path" >&2; exit 1; }
    name="$(basename "$profile")"; dir="$(dirname "$profile")"
    mkdir -p "$dir"
    last=0
    for link in "$dir"/"$name"-[0-9]*-link; do
      [[ -e "$link" || -L "$link" ]] || continue
      n="${link%-link}"; n="${n##*-}"
      if [[ "$n" =~ ^[0-9]+$ ]] && (( n > last )); then last="$n"; fi
    done
    next=$((last + 1))
    newlink="$dir/$name-$next-link"
    ln -sfn "$store_path" "$newlink"
    ln -sfn "$newlink" "$profile"
    echo "fake nix: installed $store_path as $newlink"
    ;;
  store)
    shift; [[ "${1:-}" == "add-root" ]] || { echo "fake nix: unsupported store subcommand" >&2; exit 1; }
    link="${2:-}"; [[ -n "$link" ]] || exit 2
    [[ -L "$link" ]] || { echo "fake nix: add-root target missing: $link" >&2; exit 1; }
    echo "fake nix: rooted $link -> $(readlink "$link")"
    ;;
  *) echo "fake nix: unsupported command ${1:-}" >&2; exit 1 ;;
esac
FAKE
chmod +x "$SANDBOX/bin/nix"

# ---- helpers -------------------------------------------------------------
# A valid Nix store path is <store>/<32 base32 chars>-<name>.  The adapter's
# ref hash is sha256 of the store-path string.
make_store_path() {
    local id="$1" payload="$2" version="$3"
    local path="$STORE/0123456789abcdfghijklmnpqrsvwxyz-$id-$version"
    path="$(printf '%s' "${path:0:${#STORE}+1}0123456789abcdfghijklmnpqrsvwxyz-$id-$version")"
    rm -rf -- "$path"; mkdir -p "$path/bin"
    printf '%s\n' "$payload" > "$path/bin/observer"
    printf '%s\n' "$version" > "$path/version"
    printf '%s' "$path"
}
store_digest() { python3 -c 'import hashlib,sys; print(hashlib.sha256(sys.argv[1].encode()).hexdigest())' "$1"; }
make_ref_text() {
    local id="$1" hash="$2" version="$3" store="$4"
    printf 'id=%s;source=nix;version=%s;hash=%s;proto=1;store_path=%s' "$id" "$version" "$hash" "$store"
}
jget() { python3 -c 'import json,sys; d=json.load(sys.stdin); print(eval(sys.argv[1], {}, {"d": d}))' "$1"; }

# ---- build two candidate store paths -------------------------------------
S1="$(make_store_path O1 'observer 1.0' 1.0)"
S2="$(make_store_path O2 'observer 2.0' 2.0)"
H1="$(store_digest "$S1")"
H2="$(store_digest "$S2")"
REF1="$(make_ref_text O1 "$H1" 1.0 "$S1")"
REF2="$(make_ref_text O2 "$H2" 2.0 "$S2")"
echo "S1=$S1"; echo "S2=$S2"

# ---- 0. nothing delivered yet --------------------------------------------
out="$("$ADAPTER" discover --json 2>/dev/null)"; rc=$?
assert_exit "discover with no candidates -> 5" "$rc" 5
assert_eq "discover empty count" "$(printf '%s' "$out" | jget 'd["count"]')" "0"

# ---- 1. publish (module hook writes candidate metadata) -------------------
python3 - "$S1" "$S2" <<'PY'
import os, sys, hashlib
from pathlib import Path
sys.path.insert(0, os.environ.get('ADAPTER_DIR', ''))
PY
# The adapter has no publish CLI; emulate the hook's metadata record.
# (The module ships a hook that calls adapter.publish() in-process.)
CAND_DIR="$ZAPRET_OBSERVER_NIX_STATE/candidates"
mkdir -p "$CAND_DIR"
write_candidate() {
    local id="$1" store="$2" version="$3"
    local hash; hash="$(store_digest "$store")"
    printf 'id=%s\nsource=nix\nversion=%s\nhash=%s\nstore_path=%s\nproto=1\npublished_at=2026-12-29T00:00:00Z\n' \
        "$id" "$version" "$hash" "$store" > "$CAND_DIR/$id.meta"
}
write_candidate O1 "$S1" 1.0
write_candidate O2 "$S2" 2.0
out="$("$ADAPTER" discover --json)"; rc=$?
assert_exit "discover lists candidates -> 0" "$rc" 0
assert_eq "discover adapter name" "$(printf '%s' "$out" | jget 'd["adapter"]')" "nix"
assert_eq "discover count" "$(printf '%s' "$out" | jget 'd["count"]')" "2"

# ---- 2. retain + prepare ---------------------------------------------------
"$ADAPTER" retain --ref-text "$REF1" --json >/dev/null; rc=$?
assert_exit "retain O1 exit 0" "$rc" 0
[[ -f "$ZAPRET_OBSERVER_NIX_STATE/claims/O1.claim" ]] && pass "retain writes claim" || fail "retain writes claim"
[[ -L "$ZAPRET_OBSERVER_NIX_STATE/gc-roots/candidate-O1" ]] && pass "retain creates candidate GC root" || fail "retain creates candidate GC root"
out="$("$ADAPTER" prepare --ref-text "$REF1" --json)"; rc=$?
assert_exit "prepare O1 exit 0" "$rc" 0
assert_eq "prepare returns launch_ref staged_dir" "$(printf '%s' "$out" | jget 'd["launch_ref"]["staged_dir"].endswith("/staging/O1")')" "True"
assert_eq "prepare staged symlink -> store" "$(readlink "$ZAPRET_OBSERVER_NIX_STATE/staging/O1")" "$S1"
out2="$("$ADAPTER" prepare --ref-text "$REF1" --json)"; rc=$?
assert_exit "prepare O1 idempotent exit 0" "$rc" 0
assert_eq "prepare idempotent same staged dir" "$(printf '%s' "$out2" | jget 'd["launch_ref"]["staged_dir"]')" "$ZAPRET_OBSERVER_NIX_STATE/staging/O1"

# ---- 3. select CAS --------------------------------------------------------
out="$("$ADAPTER" select --ref-text "$REF1" --expected-active "" --json 2>/dev/null)"; rc=$?
assert_exit "select O1 with expected empty" "$rc" 0
assert_eq "select action switched" "$(printf '%s' "$out" | jget 'd["action"]')" "switched"
assert_eq "dedicated profile generation 1 active" "$("$ADAPTER" status --json | jget 'd["current_generation"]')" "1"
assert_eq "profile symlink points at generation 1" "$(basename "$(readlink "$ZAPRET_OBSERVER_NIX_PROFILE")")" "profile-1-link"
"$ADAPTER" select --ref-text "$REF2" --expected-active "O0" --json >/dev/null 2>&1; rc=$?
assert_exit "select wrong expected -> 6" "$rc" 6
out="$("$ADAPTER" select --ref-text "$REF1" --expected-active "O1" --json)"; rc=$?
assert_exit "select same -> 0" "$rc" 0
assert_eq "select same action unchanged" "$(printf '%s' "$out" | jget 'd["action"]')" "unchanged"

# ---- 4. prepare + select O2, reserve root, then restore --------------------
"$ADAPTER" retain --ref-text "$REF2" --json >/dev/null
"$ADAPTER" prepare --ref-text "$REF2" --json >/dev/null; rc=$?
assert_exit "prepare O2 exit 0" "$rc" 0
out="$("$ADAPTER" select --ref-text "$REF2" --expected-active "O1" --json)"; rc=$?
assert_exit "select O2 exit 0" "$rc" 0
assert_eq "select O2 switched generation 2" "$(printf '%s' "$out" | jget 'd["generation"]')" "2"
[[ -L "$ZAPRET_OBSERVER_NIX_STATE/gc-roots/reserve-O1" ]] && pass "reserve GC root created for previous active O1" || fail "reserve GC root created for previous active O1"
assert_eq "reserve root -> O1 store path" "$(readlink "$ZAPRET_OBSERVER_NIX_STATE/gc-roots/reserve-O1")" "$S1"
out="$("$ADAPTER" restore --previous O1 --json)"; rc=$?
assert_exit "restore O1 exit 0" "$rc" 0
assert_eq "restore action restored" "$(printf '%s' "$out" | jget 'd["action"]')" "restored"
assert_eq "restore points profile at generation of O1" "$("$ADAPTER" status --json | jget 'd["active"]["id"]')" "O1"
"$ADAPTER" restore --json >/dev/null; rc=$?
assert_exit "restore (no arg) to previous generation exit 0" "$rc" 0
assert_eq "restore no-arg active id is the other generation" "$("$ADAPTER" status --json | jget 'd["active"]["id"]')" "O2"

# ---- 5. release rules ------------------------------------------------------
"$ADAPTER" select --ref-text "$REF1" --expected-active "O2" --json >/dev/null; rc=$?
assert_exit "switch back to O1 exit 0" "$rc" 0
"$ADAPTER" release --ref-text "$REF1" --json >/dev/null 2>&1; rc=$?
assert_exit "release active refused -> 4" "$rc" 4
"$ADAPTER" release --ref-text "$REF2" --json >/dev/null; rc=$?
assert_exit "release inactive O2 exit 0" "$rc" 0
[[ ! -e "$ZAPRET_OBSERVER_NIX_STATE/staging/O2" ]] && pass "release removes staging entry" || fail "release removes staging entry"
[[ ! -e "$ZAPRET_OBSERVER_NIX_STATE/gc-roots/candidate-O2" ]] && pass "release removes candidate GC root" || fail "release removes candidate GC root"

# ---- 6. tamper / bad refs ---------------------------------------------------
BAD="$(make_ref_text O1 "$(printf 'a%.0s' {1..64})" 1.0 "$S1")"
"$ADAPTER" retain --ref-text "$BAD" --json >/dev/null 2>&1; rc=$?
assert_exit "hash mismatch rejected -> 4" "$rc" 4
"$ADAPTER" retain --ref-text "id=../etc;source=nix;version=1;hash=$H1;proto=1;store_path=$S1" --json >/dev/null 2>&1; rc=$?
assert_exit "unsafe id rejected -> 2" "$rc" 2
"$ADAPTER" retain --ref-text "id=O3;source=nix;version=1;hash=$H1;proto=2;store_path=$S1" --json >/dev/null 2>&1; rc=$?
assert_exit "bad protocol rejected -> 2" "$rc" 2
BADSTORE_PATH="$STORE/0123456789abcdfghijklmnpqrsvwxyz-x"
BADSTORE="$(make_ref_text O9 "$(store_digest "$BADSTORE_PATH")" 1.0 "$BADSTORE_PATH")"
"$ADAPTER" retain --ref-text "$BADSTORE" --json >/dev/null 2>&1; rc=$?
assert_exit "missing store path -> 5" "$rc" 5
TRAV="$(make_ref_text O8 "$(store_digest "$S1/../evil")" 1.0 "$S1/../evil")"
"$ADAPTER" retain --ref-text "$TRAV" --json >/dev/null 2>&1; rc=$?
assert_exit "traversing store path rejected -> 4" "$rc" 4

# ---- 7. system-profile guard and never-touch observer pointers --------------
ZAPRET_OBSERVER_NIX_PROFILE=/nix/var/nix/profiles/system "$ADAPTER" status --json >/dev/null 2>&1; rc=$?
assert_exit "system profile forbidden -> 4" "$rc" 4
ZAPRET_OBSERVER_NIX_PROFILE=/nix/store/0123456789abcdfghijklmnpqrsvwxyz-x "$ADAPTER" status --json >/dev/null 2>&1; rc=$?
assert_exit "store profile forbidden -> 4" "$rc" 4
for p in current previous state generations; do
    if [[ -e "$HOME/var/lib/zapret/$p" || -L "$HOME/var/lib/zapret/$p" ]]; then
        fail "adapter must not create /var/lib/zapret/$p";
    else pass "adapter did not touch /var/lib/zapret/$p"; fi
done

echo
PASS=$PASS FAIL=$FAIL
[[ $FAIL -eq 0 ]]
