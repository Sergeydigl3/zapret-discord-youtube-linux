# pacman adapter for Observer v1

Delivery adapter for zapret-discord-youtube-linux on Arch Linux / pacman.
It packages **only the Observer delivery layer**: the candidate payload shipped
by the package, the six-operation adapter, and the pacman hook that *notifies*
the observer launcher after a package transaction.

It never owns, selects or rolls back zapret generations. Observer state paths
(`/var/lib/zapret/current`, `/var/lib/zapret/previous`, `/var/lib/zapret/state`,
`/var/lib/zapret/generations`) are created and owned by the observer, never by
this package; see [TASK.md](../../TASK.md) §3 and §4.

## Package layout

| Path | Owner | Purpose |
|---|---|---|
| `/usr/libexec/zapret-observer/pacman/adapter.py` | package | Adapter implementation (Observer v1 contract). |
| `/usr/libexec/zapret-observer/pacman/{discover,retain,prepare,select,restore,release}.sh` | package | Thin shell entry points; exec `adapter.py` with the same args. |
| `/usr/libexec/zapret-observer/pacman/adapter.sh` | package | Generic entry point: `adapter.sh <command> ...`. |
| `/usr/libexec/zapret-observer/pacman/notify.sh` | package | Hook notifier: queues a notification file, optionally sends SIGUSR1 to the launcher. |
| `/usr/share/zapret-observer/candidate/<id>/` | package | Immutable candidate payload: `files/`, `manifest`, `manifest.sha256`. |
| `/usr/share/libalpm/hooks/zapret-observer.hook` | package | Pacman hook: triggers on zapret-observer Install/Upgrade/Remove, PostTransaction. |
| `/usr/share/libalpm/scripts/zapret-observer-pacman.hook.sh` | package | Hook body: calls `notify.sh` only. |
| `/usr/lib/tmpfiles.d/zapret-observer-pacman.conf` | package | Adapter-owned state/runtime dirs only. |
| `/usr/lib/systemd/system/zapret-observer-launcher.{service,socket}` | package | Launcher snippets (placeholder ExecStart; observer core overrides). |
| `/usr/lib/systemd/system/zapret-observer-pacman-sync.{service,timer}` | package | Periodic reconcile of queued notifications. |
| `/var/lib/zapret-observer/` | adapter state | `active`, `staging/`, `claims/`, `locks/`, `notifications/`. |
| `/var/lib/zapret/{current,previous,state,generations}` | **observer** | **Never touched by this package.** |

`PKGBUILD` builds the candidate payload from `payload/candidate-metadata.template`
into `/usr/share/zapret-observer/candidate/$pkgname-$pkgver` and generates its
format-1 manifest with `payload/make-manifest.sh`.

## Delivery contract (six operations)

All six operations are implemented by `zapret-observer-adapter/adapter.py` and
reachable in two ways:

- **CLI** through `adapter.sh <command>` (or the per-command wrappers
  `discover.sh`, `retain.sh`, `prepare.sh`, `select.sh`, `restore.sh`,
  `release.sh`). Every command accepts `--json` for a single JSON object on
  stdout; diagnostics go to stderr. Exit codes follow Observer v1: `0` success,
  `2` bad request, `3` busy, `4` policy refusal, `5` insufficient data,
  `6` candidate rejected / rolled back, `7` recovery failed.
- **In-process** via `from adapter import PacmanAdapter`, which implements the
  observer core `DeliveryAdapter` protocol (`observer/core/adapter.py`):
  `discover() -> CandidateRef | None`, `retain(ref)`, `prepare(ref) ->
  LaunchRef` (with `.path` = staged dir), `select(ref, expectedActive) ->
  LaunchRef`, `restore(previous)`, `release(ref)`, `name == "pacman"`.
  Errors are raised as the core exception classes when `observer.core` is
  importable (`CandidateRejected`=6, `PolicyDenied`=4, `OpBusy`=3,
  `RecoveryFailed`=7, `InvalidRequest`=2), otherwise as `AdapterError` with
  `.exit_code`. In-process calls emit nothing on stdout.

A **ref** is a `KEY=VALUE` file (see `ref.example`): `id`, `source`,
`version`, `hash` (sha256 of the payload archive, or of `files/` content
when no archive is shipped), `proto=1`, optional `manifest_hash`,
`provenance`, `issued_at`, `expires_at`. Pass it as `--ref-file FILE` or
inline as `--ref-text "id=...;source=...;..."`.

| Operation | Behaviour |
|---|---|
| `discover` | CLI lists candidate dirs under `/usr/share/zapret-observer/candidate` that have a `manifest` (returns entries with `id`, `manifest_hash`, `candidate_dir`); in-process returns the newest candidate as a `CandidateRef` (or `None`). |
| `retain(ref)` | Re-verifies the candidate (manifest hash, manifest rows, every file hash/size, symlink containment, optional payload archive hash) and records a claim under `staging/claims`. Pins the candidate. |
| `prepare(ref) -> LaunchRef` | Re-verifies, then copies the immutable payload into `/var/lib/zapret-observer/staging/<id>`, re-verifies the staged copy, and returns a `LaunchRef` with `staged_dir`. Idempotent for the same `id`+`hash`. |
| `select(ref, expectedActive)` | Compare-and-swap: rejects with exit `6` if the adapter's `active` id differs from `expectedActive`; returns `unchanged` if already active; otherwise re-verifies the staged copy and atomically updates `/var/lib/zapret-observer/active`. |
| `restore(previous)` | Re-verifies the staged `previous` copy and atomically repoints `active` to it (exit `7` if it is not staged or fails verification). With no argument, clears `active`. |
| `release(ref)` | Refuses to release the active candidate (exit `4`); otherwise removes the claim and staging dir for the ref. |

The adapter only records the adapter's own `active` pointer. It never writes
`/var/lib/zapret/current`, `/var/lib/zapret/previous`, `/var/lib/zapret/state`
or `/var/lib/zapret/generations`, and never starts, stops or restarts any
process.

## Hook notification semantics

`zapret-observer.hook` runs as a libalpm `PostTransaction` hook for
Install/Upgrade/Remove of `zapret-observer`. It runs
`zapret-observer-pacman.hook.sh %o %v`, which calls `notify.sh <reason> <version>`.

- **Notification only.** `notify.sh` writes a durable notification file
  `/var/lib/zapret-observer/notifications/<stamp>.<pid>.json` (bounded queue,
  64 newest kept) and, if `launcher.pid` names a live process whose
  `/proc/<pid>/cmdline` contains `zapret-observer`+`launcher`, sends it
  `SIGUSR1`. Nothing else.
- **No activation.** The hook never calls `systemctl`, never restarts or stops
  `zapret.service`, never runs `select`/`restore` and never edits
  `/var/lib/zapret/current` or `previous`. A running zapret process is not
  restarted by a package transaction.
- **Idempotent / lossy-tolerant.** A repeated notification is just another
  file; the launcher's next reconcile consumes the queue, so a missed wake-up
  (launcher down, SIGUSR1 not delivered) is detected by the next reconcile.
  `zapret-observer-pacman-sync.timer` provides that periodic reconcile.
- **Non-fatal.** The hook exits `0` even if notification fails, so pacman
  transactions are never blocked by the observer.
- **No auto-activation.** Package install/upgrade only makes a new candidate
  visible in the package dir; the launcher must run `discover` → `retain` →
  `prepare` → `select` explicitly. The active observer slot is never
  overwritten by the package.

## Rollback semantics

- **Observer rollback is a launcher concern.** The package never rolls back
  and never runs `pacman -R` to switch versions. `restore(previous)` only
  repoints the adapter's own `active` pointer to an already-staged previous
  candidate after re-verifying it; the observer's own `previous` generation
  pointer and `/var/lib/zapret/current` remain untouched by this package.
- **Failed new candidate.** If the observer rejects a candidate (exit `6` from
  `select`, or a failed verification with exit `4`), the adapter leaves the
  previous `active` value intact; the caller can `restore` the previous
  confirmed generation. Verification failures never mutate `active`.
- **Restore failure.** If the previous candidate is missing, not staged, or
  fails re-verification, `restore` returns exit `7` and does not change
  `active` — recovery failed, surfaced to the observer.
- **Package removal.** `zapret-observer.install` stops only units this package
  ships (`zapret-observer-pacman-sync.timer`, `zapret-observer-launcher.socket`)
  and notifies the launcher; it does not stop `zapret.service` or delete
  `/var/lib/zapret` or `/var/lib/zapret-observer` state.
- **Observer rollback of the observer itself** (`observer self rollback`) is
  owned by the launcher and out of scope for this adapter.

## Testing

`tests/test-adapter.sh` runs the full contract in a sandboxed `$HOME` root
(no root, no pacman, no systemd): discover, retain, idempotent prepare, select
compare-and-swap, restore, release refusal, tamper detection, bad protocol /
traversal rejection, "never creates `/var/lib/zapret/current|previous`", hook
notification file + reason, and policy checks that the notifier does not call
`systemctl` and the PKGBUILD does not own observer pointers.

```bash
bash contrib/pacman/tests/test-adapter.sh
```

## Build

```bash
cd contrib/pacman
makepkg -si          # or: PACMAN_ADAPTER_SRC=$PWD makepkg
```
