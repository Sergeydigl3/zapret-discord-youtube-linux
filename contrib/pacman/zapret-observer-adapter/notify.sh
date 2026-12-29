#!/usr/bin/env bash
# zapret-observer -- pacman hook notifier (Observer v1).
#
# Pacman runs this from zapret-observer.hook after package transactions that
# add/upgrade/remove zapret-observer.  The hook ONLY notifies the observer
# launcher; it never selects, activates, restarts or rolls back anything:
#
#   * It drops a durable notification file (state/notifications/<stamp>.json)
#     so a missed launcher wake-up is detected by the next reconcile.
#   * It sends SIGUSR1 to the launcher PID from launcher.pid, if that process
#     is alive and really is the launcher (cmdline check).
#   * It never calls systemctl, never touches /var/lib/zapret/current or
#     /var/lib/zapret/previous, never touches zapret.service.
#
# Usage: zapret-observer-notify <reason> [new-version]
#   reason: install | upgrade | remove | manual
# Exit: 0 notified/queued, 4 policy/unsafe state dir, 7 cannot record.
set -u

STATE_DIR="${ZAPRET_OBSERVER_STATE_DIR:-/var/lib/zapret-observer}"
NOTIFY_DIR="$STATE_DIR/notifications"
PID_FILE="$STATE_DIR/launcher.pid"
REASON="${1:-manual}"
NEW_VERSION="${2:-}"

case "$STATE_DIR" in
    /*) ;;
    *) echo "zapret-observer-notify: refusing relative state dir '$STATE_DIR'" >&2; exit 4 ;;
esac
case "$STATE_DIR" in
    */../*|*/..|*/./*|*/.|*//*)
        echo "zapret-observer-notify: refusing unsafe state dir '$STATE_DIR'" >&2; exit 4 ;;
esac
case "$REASON" in
    install|upgrade|remove|manual) ;;
    *) REASON="manual" ;;
esac
case "$NEW_VERSION" in
    *[!A-Za-z0-9._+~-]*) NEW_VERSION="" ;;
esac

if ! mkdir -p -- "$NOTIFY_DIR" 2>/dev/null; then
    echo "zapret-observer-notify: cannot create '$NOTIFY_DIR'" >&2
    exit 7
fi

stamp="$(date -u +%Y%m%dT%H%M%SZ)"
nonce="$$"
tmp="$NOTIFY_DIR/.tmp.$stamp.$nonce"
final="$NOTIFY_DIR/$stamp.$nonce.json"
if ! printf '{"api":1,"event":"package","reason":"%s","new_version":"%s","at":"%s","pid":%s}\n' \
        "$REASON" "$NEW_VERSION" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$$" > "$tmp" 2>/dev/null; then
    echo "zapret-observer-notify: cannot write notification" >&2
    exit 7
fi
if ! mv -f -- "$tmp" "$final" 2>/dev/null; then
    rm -f -- "$tmp" 2>/dev/null
    echo "zapret-observer-notify: cannot publish notification" >&2
    exit 7
fi
# Keep the notification queue bounded; the launcher consumes files itself.
ls -1t -- "$NOTIFY_DIR"/*.json 2>/dev/null | tail -n +65 | while IFS= read -r old; do
    rm -f -- "$old" 2>/dev/null || true
done

# Wake the launcher, but only if the PID is alive and is the launcher binary.
if [[ -r "$PID_FILE" ]]; then
    launcher_pid="$(head -n 1 -- "$PID_FILE" 2>/dev/null | tr -cd '0-9')"
    if [[ -n "$launcher_pid" ]] && kill -0 "$launcher_pid" 2>/dev/null; then
        cmdline="$(tr '\0' ' ' < "/proc/$launcher_pid/cmdline" 2>/dev/null || true)"
        case "$cmdline" in
            *zapret-observer*launcher*|*zapret-observer-launcher*)
                kill -USR1 "$launcher_pid" 2>/dev/null || true
                ;;
        esac
    fi
fi
echo "zapret-observer-notify: queued $REASON notification ($final)" >&2
exit 0
