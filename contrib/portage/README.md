# Portage delivery adapter for Observer v1

`net-misc/zapret-observer` (overlay: `contrib/portage`) delivers the Observer v1
code as a **candidate** release and lets the launcher self-test and activate it.
It never switches the active Observer on install and never touches the active
zapret.

## What is in this directory

| Path | Purpose |
|---|---|
| `net-misc/zapret-observer/zapret-observer-1.0.0.ebuild` | overlay ebuild; SLOT = release major.minor |
| `net-misc/zapret-observer/files/adapter.py` | delivery adapter (six contract ops, stdlib Python) |
| `net-misc/zapret-observer/files/notify.sh` | post-install notifier (writes notification, wakes launcher) |
| `net-misc/zapret-observer/files/observer-entry` | per-slot launcher entry (`.../observer`) |
| `net-misc/zapret-observer/files/zapret-observer-portage.tmpfiles.conf` | state dirs under `/var/lib/zapret-observer` |
| `metadata/layout.conf`, `profiles/repo_name` | Gentoo overlay metadata (`masters = gentoo`) |
| `tests/test_portage_adapter.py` | unit + integration tests (stdlib `unittest`) |

## SLOT and paths

`SLOT` is the release major.minor (`ver_cut 1-2`), so several Observer releases
can be installed side by side. Each slot gets its own directory:

```
/usr/libexec/zapret-observer/portage/<version>/          # this slot's code
/usr/libexec/zapret-observer/portage/<version>/observer   # launcher entry
/usr/libexec/zapret-observer/portage/<version>/adapter/adapter.py
/usr/share/zapret-observer/portage/<version>/meta.json    # candidate metadata
```

The active pointer is **not** a package path:

```
/var/lib/zapret-observer/observer-current -> /usr/libexec/zapret-observer/portage/<version>
```

`pkg_postinst` only writes a notification under
`/var/lib/zapret-observer/notifications/` and wakes the launcher if it is
running. The launcher self-tests the new release and atomically switches
`observer-current` itself (the adapter's `select`/`restore` do that on the
launcher's request).

## What the package never touches

`/var/lib/zapret/current`, `/var/lib/zapret/previous`, `/var/lib/zapret/state`,
`/var/lib/zapret/generations`, `/Applications/zapret`, `zapret.service`.
The ebuild body contains no `ln -s`, no `systemctl`, no writes under
`/var/lib/zapret`; the tests assert this statically and by snapshotting a
protected tree.

## Overlay usage

```sh
# 1. Register the overlay (any name; masters = gentoo must resolve).
cat >> /etc/portage/repos.conf <<'EOF'
[zapret-observer]
location = /path/to/zapret-linux-upstream/contrib/portage
masters = gentoo
auto-sync = no
EOF

# 2. Install a candidate release into its own slot.
emerge --ask net-misc/zapret-observer

# 3. Keep the package in the world set so depclean does not remove it.
#    (emerge --ask already adds it; to pin a specific active slot:)
echo 'net-misc/zapret-observer:1.0' >> /var/lib/portage/world

# 4. Inspect and drive activation through the Observer/launcher, not Portage:
observer status --json
observer self status
observer self rollback
```

The ebuild expects the Observer source tree next to the overlay checkout
(`<checkout>/observer`, resolved from `PORTAGE_OVERLAY` or `FILESDIR`).

## Adapter contract

`adapter.py` implements the six Observer v1 delivery operations:

```
discover() -> CandidateRef
retain(ref)
prepare(ref) -> LaunchRef
select(ref, expectedActive)
restore(previous)
release(ref)
```

API use (in-process, e.g. from the engine) returns the canonical
`observer.core.adapter` types when importable and `Ref` otherwise; `Ref` carries
`id/source/version/hash/proto/path/slot/entrypoint` and duck-types
`digest`/`candidate` so it satisfies the engine's `LaunchRef` checks.
`Ref.to_ref()` returns the plain dict with the canonical `CandidateRef` field
names for future core wiring.

CLI use (`--json` or `ZAPRET_OBSERVER_JSON=1`) emits one JSON object on stdout,
diagnostics on stderr, and the Observer v1 exit codes (0 ok, 2 bad request,
3 busy, 4 policy, 5 no data, 6 rejected, 7 recovery).

### Behaviour notes

* `select` refuses (exit 6) when the expected active identity no longer matches
  the `observer-current` pointer. It accepts `portage-<version>` / "" from the
  launcher and the engine's generation id (`gen-...`) or None, which the engine
  already guards under its state lock.
* Repeated `select` of the already-active slot is a no-op (no second launch).
* `restore` switches `observer-current` back to the previous slot; a missing or
  incomplete slot fails with exit 7.
* `release` refuses to release the currently active slot (exit 4).
* A slot is considered usable only when `core/adapter.py`, `core/engine.py` and
  `observer` are present (an incomplete or symlinked slot is ignored).

## Environment variables (tests / staging)

| Variable | Default |
|---|---|
| `ZAPRET_OBSERVER_PORTAGE_ROOT` | `/` (containment root for tests; must be `/`, `$HOME` or below) |
| `ZAPRET_OBSERVER_STATE_DIR` | `/var/lib/zapret-observer` |
| `ZAPRET_OBSERVER_PORTAGE_SLOT_ROOT` | `/usr/libexec/zapret-observer/portage` |
| `ZAPRET_OBSERVER_PORTAGE_META_ROOT` | `/usr/share/zapret-observer/portage` |
| `ZAPRET_OBSERVER_ACTIVE_POINTER` | `/var/lib/zapret-observer/observer-current` |
| `ZAPRET_OBSERVER_JSON` | unset; `1` = same as `--json` |
| `ZAPRET_OBSERVER_LOCK_TIMEOUT` | `15` seconds |

## Tests

```sh
# from the repository root
python3 -m unittest discover -s contrib/portage/tests -p 'test_*.py' -v
```

The suite covers discovery, retain/prepare, atomic pointer switching, the
stale-active guard, idempotent select, restore, release, the no-touch
invariants, the notify helper, and (when host Portage is importable) real
Portage metadata evaluation of the ebuild's SLOT/EAPI plus an end-to-end
Observer engine run wired to the real adapter.
