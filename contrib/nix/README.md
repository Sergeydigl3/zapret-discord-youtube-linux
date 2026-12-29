# Nix adapter for Observer v1

Delivery adapter for zapret-discord-youtube-linux on NixOS / Nix with a
dedicated Nix profile. It packages **only the Observer delivery layer**:
the Observer CLI, the six-operation adapter, and a NixOS / Home-Manager
module that wires the observer units.

It never owns, selects or rolls back zapret generations. It never runs
`nixos-rebuild`, never rolls back the system, and never switches the system
profile. Observer state paths (`/var/lib/zapret/current`, `/var/lib/zapret/previous`,
`/var/lib/zapret/state`, `/var/lib/zapret/generations`) are created and owned
by the Observer, never by this adapter; see [TASK.md](../../TASK.md) §3 and §4.

## Files

| Path | Purpose |
|---|---|
| `flake.nix` | Flake outputs: `packages.<system>.zapret-observer`, `nixosModules.zapret-observer`, `homeManagerModules.zapret-observer`. |
| `nix/package.nix` | Package derivation: Observer CLI from `observer/`, Nix adapter, stable wrapper `zapret-observer-nix-adapter`. |
| `nix/module.nix` | NixOS / Home-Manager module: `services.zapret-observer.*` (observer systemd service + timer, adapter state dirs, no zapret control). |
| `zapret-observer-adapter/adapter.py` | The adapter implementation (six operations, profile generations, GC roots). |
| `zapret-observer-adapter/{adapter,discover,retain,prepare,select,restore,release}.sh` | Thin shell entry points; exec `adapter.py` with the same args. |
| `ref.example` | Example `CandidateRef` / `LaunchRef` (KEY=VALUE). |
| `tests/test-adapter.sh` | Self-contained contract test (sandboxed store root, fake `nix` binary). |

## Install

```bash
# Flake (any Nix host):
nix build .#zapret-observer
nix profile install .#zapret-observer

# NixOS / Home-Manager:
services.zapret-observer.enable = true;
# or: inputs.zapret-observer.url = "..."; imports = [ inputs.zapret-observer.nixosModules.zapret-observer ];
```

The module creates only the adapter-owned state directory
`/var/lib/zapret-observer/nix/` (dedicated profile, GC roots, staging, locks,
notifications). It ships the `zapret-observer.service` oneshot (runs
`observer update`) and the `zapret-observer.timer` (default every 6 h), with
`ProtectSystem=strict` and write access limited to the state/cache/run dirs.
It never adds, edits or restarts a zapret unit.

## Dedicated Observer profile (Nix store paths)

A candidate is an immutable Nix store path with its dependencies, delivered by
the system package manager (a new store path), not by a mutable slot. The
adapter keeps these in a **dedicated profile that belongs to the Observer**, not
the system profile:

```
/var/lib/zapret-observer/nix/
  profile                       -> profile-<n>-link   (current generation)
  profile-1-link                -> /nix/store/<hash>-observer-<ver>
  profile-2-link                -> ...
  profile-<n>-link.meta         id/hash/version/store_path/generation
  candidates/<id>.meta          published candidate metadata
  claims/<id>.claim             retained candidate
  staging/<id>                  stable symlink -> store path
  gc-roots/candidate-<id>       GC root -> candidate store path
  gc-roots/reserve-<id>         GC root -> previous active store path
  locks/, notifications/
```

`select` switches only this dedicated profile (`nix profile install --profile
<profile> --no-connect <store_path>`, creating `profile-<n>-link`), then records
the candidate metadata on the new generation. `restore` does a local symlink
swap in the same dedicated profile directory (`profile -> profile-<n>-link`),
like `nix-env --rollback`. The system profile
(`/nix/var/nix/profiles/system`, `/nix/var/nix/profiles/default`) is refused
by the adapter with exit code `4`; the observer profile must never live in the
Nix store either.

## GC roots

- `retain` / `prepare` create `gc-roots/candidate-<id>` pointing at the
  candidate store path, and call `nix store add-root --indirect --realise` when
  nix is available (the symlink alone is kept otherwise).
- `select` with a new candidate first creates `gc-roots/reserve-<id>` for the
  **previous active** store path (the reserve for rollback), then roots the new
  candidate.
- `restore` roots the restored generation as reserve as well.
- `release` refuses the active candidate (exit `4`) and removes the candidate
  root, claim and staging entry of an inactive one.

## Delivery contract (six operations)

All six operations are in `zapret-observer-adapter/adapter.py`, reachable
through `adapter.sh <command>` or the per-command wrappers. `--json` emits one
JSON object on stdout; diagnostics go to stderr. Exit codes follow Observer v1:
`0` success, `2` bad request, `3` busy, `4` policy refusal, `5` insufficient
data, `6` candidate rejected / rolled back, `7` recovery failed.

A **ref** is a `KEY=VALUE` file (see `ref.example`): `id`, `source=nix`,
`version`, `hash` (sha256 of the store path string), `proto=1`, `store_path`
(the immutable store path), optional `manifest_hash`, `provenance`, `issued_at`,
`expires_at`. Pass it as `--ref-file FILE` or inline as `--ref-text "id=...;..."`.

| Operation | Behaviour |
|---|---|
| `discover` | Lists published candidates (`candidates/*.meta`) whose store path exists; returns a `CandidateRef` (`None` / exit `5` when empty). |
| `retain(ref)` | Re-verifies the store path prefix, identity hash and candidate metadata, creates the candidate GC root and a claim under `claims/`. |
| `prepare(ref) -> LaunchRef` | Re-verifies, creates the stable `staging/<id>` symlink to the store path (no copy; content stays in the store), roots it. Idempotent for the same `id` + `store_path`. |
| `select(ref, expectedActive)` | Compare-and-swap on the dedicated profile's current generation: rejects with exit `6` if the active candidate id differs from `expectedActive`; returns `unchanged` if already active; otherwise roots the previous active as reserve and installs a new dedicated-profile generation. |
| `restore(previous)` | With a candidate id (`--previous O1`), a generation number (`--generation N`), a ref, or no argument, repoints the dedicated profile symlink to an existing generation after checking its target exists; exit `7` if it is missing/broken. |
| `release(ref)` | Refuses to release the active candidate (exit `4`); otherwise removes claim, staging entry and candidate GC root. |

The adapter only manages its own metadata under `/var/lib/zapret-observer/nix`
and the dedicated profile. It never writes
`/var/lib/zapret/{current,previous,state,generations}` and never starts, stops
or restarts any process.

### `publish` (delivery side)

The module / delivery hook records a newly delivered store path as a candidate
(`adapter.publish(id, store_path, version=...)`, or the equivalent
`candidates/<id>.meta` file). Re-publishing the same store path for the same id
is a no-op: a repeated notification never creates a second launch. The launcher
must then run `discover` -> `retain` -> `prepare` -> `select` explicitly;
package delivery never activates anything.

## Rollback semantics

- **Accepting a candidate** (`select`): if the active id changed since
  validation, the switch is rejected (exit `6`) and the previous generation
  stays active.
- **Rejecting / rolling back a failed candidate** (`restore`): only the
  dedicated Observer profile moves to an earlier generation; the Observer
  itself and the running zapret process/replacements are untouched. No
  `nixos-rebuild`, no system rollback, no `nix profile remove`.
- **Generation pointed at a store path**: the reserve GC root keeps the
  previous `profile-<n>-link` target alive through `nix-collect-garbage` while
  it is the configured reserve. Old generations are never deleted while they
  are the active or reserve generation.
- **Observer rollback of the observer itself** (`observer self rollback`) is
  owned by the launcher and out of scope for this adapter.

## Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `ZAPRET_OBSERVER_NIX_STATE` | `/var/lib/zapret-observer/nix` | Adapter state dir (profile lives inside). |
| `ZAPRET_OBSERVER_NIX_PROFILE` | `<state>/profile` | Dedicated Observer profile path. |
| `ZAPRET_OBSERVER_NIX_CANDIDATES` | `<state>/candidates` | Published candidate metadata dir. |
| `ZAPRET_OBSERVER_NIX_STAGING` | `<state>/staging` | Stable `<id>` symlinks. |
| `ZAPRET_OBSERVER_NIX_GC_ROOTS` | `<state>/gc-roots` | Candidate + reserve GC roots. |
| `ZAPRET_OBSERVER_NIX_STORE_ROOT` | `/nix/store` | Store prefix (sandbox/tests only). |
| `ZAPRET_OBSERVER_NIX_BIN` | `nix` | Nix binary; the module/wrapper sets it. |
| `ZAPRET_OBSERVER_NIX_LOCK_TIMEOUT` | `10` | Seconds to wait for the op lock (busy -> exit `3`). |
| `ZAPRET_OBSERVER_JSON=1` | unset | Set by `--json`; single JSON object on stdout. |

## Testing

`tests/test-adapter.sh` runs the full contract in a sandboxed `$HOME` root (no
root, no real Nix store, no systemd, no network), with a fake `nix` binary that
emulates `nix profile install` generation links: discover, retain, idempotent
prepare, select compare-and-swap, reserve + candidate GC roots, restore by id /
by generation / no argument, release refusal, tamper and bad-ref rejection,
missing store path (exit `5`), the system-profile guard (exit `4`), and the
check that the adapter never creates `/var/lib/zapret/{current,previous,state,
generations}`.

```bash
bash contrib/nix/tests/test-adapter.sh
```

## Design assumptions / open points

- A real `nix` binary is required for `select` (new generation) and for
  `nix store add-root`; the sandbox test uses a fake and the store root
  override. NixOS hosts using the flake provide both through the package.
- `hash` is sha256 of the store-path string (a stable closure identity); the
  manifest/hash verification of the archive itself belongs to the observer's
  candidate validation step, not to this delivery adapter.
- The module ships the Observer units only; `zapret.service` is a separate unit
  owned by the observer core and is never edited or restarted by this module.
- The module does not register a nix profile hook: the delivery hook is
  expected to call `adapter.publish` (or write `candidates/<id>.meta`) and the
  launcher reconciles on its own timer.
