#!/usr/bin/env bash
# zapret-observer -- pacman adapter launcher wake-up (Observer v1).
#
# Periodic reconcile helper: sends SIGUSR1 to the verified launcher PID from
# /var/lib/zapret-observer/launcher.pid so a missed package notification is
# picked up at the next timer tick.  It does not queue a package notification
# (those are written only by the package hook), does not select anything and
# never touches /var/lib/zapret/{current,previous}.
#
# Exit: 0 woken or no verified launcher, 4 unsafe state dir.
set -u

STATE_DIR="${ZAPRET_OBSERVER_STATE_DIR:-/var/lib/zapret-observer}"
PID_FILE="$STATE_DIR/launcher.pid"

case "$STATE_DIR" in
    /*) ;;
    *) echo "zapret-observer-wake: refusing relative state dir '$STATE_DIR'" >&2; exit 4 ;;
esac
case "$STATE_DIR" in
    */../*|*/..|*/./*|*/.|*//*)
        echo "zapret-observer-wake: refusing unsafe state dir '$STATE_DIR'" >&2; exit 4 ;;
esac

[[ -r "$PID_FILE" ]] || { echo "zapret-observer-wake: no launcher pid file" >&2; exit 0; }
launcher_pid="$(head -n 1 -- "$PID_FILE" 2>/dev/null | tr -cd '0-9')"
[[ -n "$launcher_pid" ]] || { echo "zapret-observer-wake: empty launcher pid" >&2; exit 0; }
kill -0 "$launcher_pid" 2>/dev/null || { echo "zapret-observer-wake: launcher $launcher_pid not running" >&2; exit 0; }
cmdline="$(tr '\0' ' ' < "/proc/$launcher_pid/cmdline" 2>/dev/null || true)"
case "$cmdline" in
    *zapret-observer*launcher*|*zapret-observer-launcher*)
        kill -USR1 "$launcher_pid" 2>/dev/null || true
        echo "zapret-observer-wake: signalled launcher $launcher_pid" >&2
        ;;
    *)
        echo "zapret-observer-wake: pid $launcher_pid is not the launcher" >&2
        ;;
esac
exit 0
