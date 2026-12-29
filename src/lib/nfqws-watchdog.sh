#!/usr/bin/env bash

# Keep the service process tied to the daemon started by start_nfqws().
# systemd can then restart the unit if nfqws exits unexpectedly.
wait_for_nfqws() {
    local pid_file="${1:?PID file path is required}"
    local pid

    while :; do
        if [[ ! -r "$pid_file" ]]; then
            echo "nfqws PID file disappeared: $pid_file" >&2
            return 1
        fi

        pid=$(<"$pid_file")
        if [[ ! "$pid" =~ ^[1-9][0-9]*$ ]] || ! kill -0 "$pid" 2>/dev/null; then
            echo "nfqws process is no longer running (PID: ${pid:-invalid})." >&2
            return 1
        fi

        sleep 1
    done
}
