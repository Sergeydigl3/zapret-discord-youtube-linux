#!/usr/bin/env bash
# libalpm PostTransaction hook body for zapret-observer (pacman adapter).
#
# Called by pacman as:
#   zapret-observer-pacman.hook.sh %o %v
# where %o is the pacman operation (Install, Upgrade, Remove) and %v the new
# package version.  This script ONLY notifies the observer launcher.  It never
# runs systemctl, never restarts zapret.service, never selects a generation and
# never touches /var/lib/zapret/{current,previous}.  Any failure is reported to
# pacman's log and is non-fatal; a missed notification is picked up by the
# launcher's next reconcile.
set -u

OP="${1:-manual}"
VER="${2:-}"
case "$OP" in
    Install)  REASON="install" ;;
    Upgrade)  REASON="upgrade" ;;
    Remove)   REASON="remove" ;;
    *)        REASON="manual" ;;
esac

NOTIFY="${ZAPRET_OBSERVER_NOTIFY:-/usr/libexec/zapret-observer/pacman/notify.sh}"
if [[ -x "$NOTIFY" ]]; then
    "$NOTIFY" "$REASON" "$VER" || echo "zapret-observer-pacman.hook: notify failed (non-fatal)" >&2
else
    echo "zapret-observer-pacman.hook: notifier not installed (non-fatal)" >&2
fi
exit 0
