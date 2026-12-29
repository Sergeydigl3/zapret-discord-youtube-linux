#!/usr/bin/env bash
# Generate a candidate payload manifest for the pacman adapter.
#
# Usage: make-manifest.sh CANDIDATE_DIR [OUT_MANIFEST]
#
# CANDIDATE_DIR must contain a files/ tree.  Writes a format-1 manifest:
#   format 1
#   <kind>\t<relpath>\t<sha256>\t<size>
# and manifest.sha256 (sha256 of the manifest itself).  Only regular files and
# relative, flat symlinks are accepted; anything else is rejected.
set -euo pipefail

cand="${1:?usage: make-manifest.sh CANDIDATE_DIR [OUT_MANIFEST]}"
out="${2:-$cand/manifest}"
files="$cand/files"

[[ -d "$files" && ! -L "$files" ]] || { echo "no files/ directory in $cand" >&2; exit 1; }

{
    printf 'format 1\n'
    # Sort for determinism.  NUL-delimited to survive odd names.
    while IFS= read -r -d '' path; do
        rel="${path#"$files"/}"
        case "$rel" in
            *$'\t'*|*$'\n'*|*'\'*|/*|*..*) echo "unsafe payload path: $rel" >&2; exit 1 ;;
        esac
        if [[ -L "$path" ]]; then
            target="$(readlink -- "$path")"
            case "$target" in
                /*|*..*|*/*) echo "unsafe symlink $rel -> $target" >&2; exit 1 ;;
            esac
            [[ -f "$path" ]] || { echo "broken symlink $rel" >&2; exit 1; }
            hash="$(sha256sum -- "$path" | awk '{print $1}')"
            printf 'file\t%s\t%s\t0\n' "$rel" "$hash"
        elif [[ -f "$path" ]]; then
            hash="$(sha256sum -- "$path" | awk '{print $1}')"
            size="$(wc -c < "$path" | tr -d ' ')"
            kind="file"
            [[ -x "$path" ]] && kind="exec"
            printf '%s\t%s\t%s\t%s\n' "$kind" "$rel" "$hash" "$size"
        fi
    done < <(find "$files" -mindepth 1 \( -type f -o -type l \) -print0 | sort -z)
} > "$out.tmp"

mv -f -- "$out.tmp" "$out"
sha256sum -- "$out" | awk '{print $1"  manifest"}' > "$out.sha256"
echo "manifest: $out"
