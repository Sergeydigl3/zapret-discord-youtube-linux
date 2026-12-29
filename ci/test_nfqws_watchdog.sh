#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
source "$ROOT_DIR/src/lib/nfqws-watchdog.sh"
tmp_dir="$(mktemp -d)"
trap 'rm -rf "$tmp_dir"' EXIT
pid_file="$tmp_dir/nfqws.pid"

# Invalid and missing PID files must fail immediately.
printf 'not-a-pid\n' > "$pid_file"
if wait_for_nfqws "$pid_file"; then
    echo "watchdog accepted an invalid PID" >&2
    exit 1
fi
rm "$pid_file"
if wait_for_nfqws "$pid_file"; then
    echo "watchdog accepted a missing PID file" >&2
    exit 1
fi

# A tracked process exiting must make the service monitor fail.
sleep 30 &
tracked_pid=$!
printf '%s\n' "$tracked_pid" > "$pid_file"
( sleep 1; kill "$tracked_pid" 2>/dev/null || true ) &
killer_pid=$!
if wait_for_nfqws "$pid_file"; then
    echo "watchdog did not detect the tracked process exit" >&2
    kill "$killer_pid" 2>/dev/null || true
    exit 1
fi
wait "$killer_pid" 2>/dev/null || true
wait "$tracked_pid" 2>/dev/null || true

grep -q '^Restart=on-failure$' "$ROOT_DIR/src/init-backends/systemd.sh"
grep -q '^RestartSec=5s$' "$ROOT_DIR/src/init-backends/systemd.sh"
echo "nfqws watchdog tests passed"
