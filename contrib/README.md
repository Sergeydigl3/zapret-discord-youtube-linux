# Delivery adapters: Portage, pacman, Nix

These directories hold the **delivery adapters** for Observer v1. They are
not zapret packages: no adapter selects, restarts or rolls back zapret, and no
adapter writes `/var/lib/zapret/{current,previous,state,generations}`. That
state belongs to the Observer (see `observer/core/paths.py` and
[docs/observer.md](../docs/observer.md)).

Common contract (TASK.md §3–§4):

```text
discover() -> CandidateRef   retain(ref)   prepare(ref) -> LaunchRef
select(ref, expected_active) restore(previous) release(ref)
```

All adapters are standard-library Python 3 behind thin `*.sh` wrappers, accept
`--json` (one object on stdout, diagnostics on stderr), and use the Observer
exit codes: `0` success, `2` bad request, `3` busy, `4` policy refusal,
`5` insufficient data, `6` candidate rejected / rolled back, `7` recovery failed.
A ref is `KEY=VALUE` (`id`, `source`, `version`, `hash`, `proto=1`, plus adapter
extras), passed as `--ref-file FILE`, `--ref-text TEXT`, or positional/`--version`
depending on the adapter. Adapter state lives under
`/var/lib/zapret-observer/`; the active zapret pointer stays under
`/var/lib/zapret/` and is never touched by an adapter.

Each adapter has its own notes and tests:

- Portage: `portage/net-misc/zapret-observer/files/README.portage`, `portage/tests/`
- pacman: `pacman/README.md`, `pacman/tests/`
- Nix: `nix/`, `nix/tests/`

## Portage (Gentoo)

`contrib/portage/` is a Gentoo overlay (`profiles/repo_name = zapret-observer`,
`metadata/layout.conf` with `masters = gentoo`, `thin-manifests = true`). The
package is `net-misc/zapret-observer`.

**SLOT scheme.** Each release gets its own `SLOT` equal to the **full package
version** (`SLOT="${PV}"`: `1.0.0` -> SLOT `1.0.0`, `1.0.1` -> SLOT `1.0.1`), so
patch releases are separate slots with separate paths and never replace each
other; multiple Observer releases coexist:

```text
/usr/libexec/zapret-observer/portage/<version>/              slot dir
/usr/libexec/zapret-observer/portage/<version>/observer      launcher entry (--version works)
/usr/libexec/zapret-observer/portage/<version>/lib/observer/ importable package (__init__/core/cli)
/usr/libexec/zapret-observer/portage/<version>/adapter/adapter.py
/usr/libexec/zapret-observer/portage/<version>/SLOT          exact version
/usr/share/zapret-observer/portage/<version>/meta.json       candidate metadata
/var/lib/zapret-observer/observer-current -> .../portage/<version>   (launcher-owned)
```

The overlay ships one ebuild per release (`zapret-observer-1.0.0.ebuild`,
`zapret-observer-1.0.1.ebuild`), which proves the patch-level SLOT separation.
The installed `<slot>/observer` imports `observer.cli` from its own slot's
`lib/`, not from `PYTHONPATH`, and supports `--version`
(`observer --version` -> `zapret-observer <version>`, rc 0) for the launcher
self-test.

**Install / update.**

```bash
# one-time: put the overlay in /etc/portage/repos.conf (or layman/eselect-repository)
emerge --ask net-misc/zapret-observer        # installs a candidate slot
```

The ebuild only installs package files, writes
`/var/lib/zapret-observer/notifications/<stamp>.json` and wakes the launcher
(SIGUSR1 to a verified `launcher.pid`). It never switches the active Observer
pointer, never touches zapret and never runs `select`; a running zapret process
is not restarted by a package transaction. The launcher self-tests the new slot
and atomically moves `observer-current` only after the test passes. Keep the
active slot out of `depclean`: have `net-misc/zapret-observer` in the world set
(`emerge -n net-misc/zapret-observer`); pin a specific active slot with the
slot-qualified atom `net-misc/zapret-observer:1.0.0` in `/var/lib/portage/world`.
`PORTAGE_SLOT_DEP` is not a Portage feature; `package.mask` only pins a version.

**Operator commands.**

```bash
emerge --ask net-misc/zapret-observer
observer status --json
observer self status            # launcher command, see docs/observer.md §8
observer self rollback
observer update --check --json
observer candidate list --json
```

**Rollback / removal.** `observer self rollback` repoints the launcher; the
previous slot stays installed until Portage removes it, and `pkg_prerm`/
`pkg_postrm` only remove package files and record a notification. An adapter
`restore` call repoints the slot pointer after re-verification; it does not
edit `/var/lib/zapret/current`.

**Adapter CLI** (`portage/net-misc/zapret-observer/files/adapter.py`, installed
per slot): `discover`, `retain|prepare|select|release --ref-file|--ref-text|--version`,
`select` also requires `--expected-active ID`, `restore [--previous ID]`.
`--json` switches to JSON. Test/override env: `ZAPRET_OBSERVER_PORTAGE_ROOT`,
`ZAPRET_OBSERVER_STATE_DIR`, `ZAPRET_OBSERVER_PORTAGE_SLOT_ROOT`,
`ZAPRET_OBSERVER_PORTAGE_META_ROOT`, `ZAPRET_OBSERVER_ACTIVE_POINTER`,
`ZAPRET_OBSERVER_JSON`, `ZAPRET_OBSERVER_LOCK_TIMEOUT`.

**Open assumptions.** Launcher/observer systemd units are launcher-owned and not
shipped by this ebuild yet; `observer-current` is the launcher-owned pointer;
the launcher self-test hook is launcher-owned. SLOT granularity is the full
package version (`SLOT="${PV}"`), even though the design text also mentions
`SLOT=0` (TASK's per-release slot wins). Observer delivery (discover/retain/
prepare/select) is a separate step by the launcher; zapret activation does not
call the adapter.

## pacman (Arch Linux)

`contrib/pacman/` builds the `zapret-observer` package with `makepkg -si` (or
`PACMAN_ADAPTER_SRC=$PWD makepkg`).

**What it installs.**

```text
/usr/libexec/zapret-observer/pacman/adapter.py + *.sh    six-operation adapter
/usr/share/zapret-observer/candidate/<id>/              candidate payload + manifest
/usr/share/libalpm/hooks/zapret-observer.hook           PostTransaction hook
/usr/share/libalpm/scripts/zapret-observer-pacman.hook.sh
/usr/lib/systemd/system/zapret-observer-*.{service,socket,timer}
/usr/lib/tmpfiles.d/zapret-observer-pacman.conf         adapter state dirs only
/var/lib/zapret-observer/{active,staging,claims,locks,notifications}
```

**Hook semantics (notification only).** Install/Upgrade/Remove of
`zapret-observer` runs `notify.sh <reason> <version>`, which writes a durable
notification file (64 newest kept) and, if `launcher.pid` is a live verified
launcher, sends it SIGUSR1. The hook never runs `systemctl`, never restarts
`zapret.service`, never calls `select`/`restore` and never edits
`/var/lib/zapret/{current,previous}`. A missed wake-up is recovered by the
launcher's next reconcile (`zapret-observer-pacman-sync.timer`, 15 min). Hook
failures are non-fatal and never block a pacman transaction.

**Adapter CLI** (`adapter.py` or `adapter.sh`, wrappers `discover.sh`, `retain.sh`,
`prepare.sh`, `select.sh`, `restore.sh`, `release.sh`): `discover`, `retain|prepare|release`,
`select --expected-active ID`, `restore [--previous ID]`; `--json` for a single
JSON object. `discover` lists candidate dirs with a manifest; `retain` verifies
manifest + every file hash/size/symlink containment and records a claim;
`prepare` stages an immutable copy and re-verifies it; `select` is compare-and-swap
(exit 6 if active changed) and atomically updates `/var/lib/zapret-observer/active`;
`restore` repoints `active` to a verified staged previous (exit 7 if missing/corrupt);
`release` refuses the active candidate (exit 4). Ref example:
`pacman/ref.example` (`id`, `source=pacman`, `version`, `hash`, `proto=1`, ...).
Test/sandbox env: `ZAPRET_OBSERVER_PACMAN_ROOT`, `ZAPRET_OBSERVER_STATE`,
`ZAPRET_OBSERVER_ZAPRET_STATE`, `ZAPRET_OBSERVER_RUN`, `ZAPRET_OBSERVER_PACKAGE`,
`ZAPRET_OBSERVER_JSON`, `ZAPRET_OBSERVER_LOCK_TIMEOUT`.

**Install / rollback.** `pacman -R zapret-observer` is not a rollback: it stops only
package-owned units and leaves `/var/lib/zapret` and `/var/lib/zapret-observer`
state intact. Rollback is the launcher's job (`observer self rollback`) or the
Observer's `observer rollback` for zapret. A refused candidate leaves `active`
unchanged. Package tests: `bash pacman/tests/test-adapter.sh`.

**Open assumptions.** The two unit snippets under `contrib/pacman/` are
placeholders whose `ExecStart` is meant to be overridden by the launcher; the
real launcher unit (`zapret-observer-launcher.service`) and socket are
launcher-owned. `pacman/tests/test-hook.sh` covers the hook notifier.

## Nix

`contrib/nix/` is a standalone flake plus NixOS/Home-Manager module:

- `flake.nix`: `packages.<system>.zapret-observer` (and `default`),
  `nixosModules.zapret-observer`, `homeManagerModules.zapret-observer`;
- `nix/package.nix` builds `zapret-observer` (CLI, wrapper over the Observer
  core from `../observer`) and `zapret-observer-nix-adapter` (wrapper over
  `adapter.sh`), and ships the adapter under
  `$out/share/zapret-observer/nix/adapter`;
- `nix/module.nix` adds `services.zapret-observer.{enable,package,stateDir,
  observerStateRoot,observerConfigRoot,autoActivate,timerInterval}` and a
  `zapret-observer` systemd service + timer. It never runs `nixos-rebuild`,
  never switches zapret generations and never writes `/var/lib/zapret`.

**Install.**

```bash
# plain profile install of the CLI + adapter
nix profile install .#zapret-observer
# or via the NixOS / Home-Manager module
# in your NixOS configuration: imports = [ inputs.zapret-observer.nixosModules.zapret-observer ];
# and services.zapret-observer.enable = true;
nixos-rebuild switch --flake .#host
home-manager switch
```

**Dedicated profile, generations and GC roots.** The adapter keeps its own
Observer profile, never the system profile:

```text
/var/lib/zapret-observer/nix/profile -> profile-<n>-link     (dedicated Nix profile)
/var/lib/zapret-observer/nix/candidates/<id>.meta
/var/lib/zapret-observer/nix/staging/<id> -> /nix/store/<hash>-...
/var/lib/zapret-observer/nix/gc-roots/candidate-<id>        GC root for the candidate
/var/lib/zapret-observer/nix/gc-roots/reserve-<id>          GC root for the reserve
```

`retain`/`prepare` create the candidate GC root (`nix store add-root --indirect
--realise` when nix is available); `select` keeps the previous active store path
as the reserve root and then runs `nix profile install --profile <profile>
--no-connect <store_path>` to create a new generation of the dedicated profile;
`restore --previous <id|generation>`/`--generation N` repoints only that
profile's symlink (never `/nix/var/nix/profiles/system`, never
`nixos-rebuild --rollback`); `release` removes the candidate root but refuses the
active one (exit 4). `select` is compare-and-swap on the profile's current
generation metadata (exit 6 if `expectedActive` differs).

**Adapter CLI** (`zapret-observer-adapter/adapter.py`, `adapter.sh`, per-command
wrappers): `discover`, `retain|prepare|release --ref-file|--ref-text`,
`select --expected-active ID`, `restore [--previous ID | --generation N]`,
`status` (informational JSON: profile, current generation, active, generations);
`--json` for JSON. Refs are `KEY=VALUE` (`id`, `source=nix`, `version`,
`hash=sha256(store_path)`, `proto=1`, `store_path=/nix/store/<32>-name`). Env:
`ZAPRET_OBSERVER_NIX_STATE`, `_PROFILE`, `_CANDIDATES`, `_STAGING`, `_GC_ROOTS`,
`_STORE_ROOT` (tests sandbox), `_BIN`, `_LOCK_TIMEOUT`.

**Open assumptions.** The Nix module's service runs `zapret-observer update` on a
timer; `autoActivate` is exposed but the adapter itself does not switch zapret
generations. The flake and module evaluate under nix-instantiate (mocked
nixpkgs), but the adapter was exercised against a sandboxed store layout with a
fake `nix` binary (`nix/tests/test-adapter.sh`), not a live `/nix/store`. Never
document or perform a full-system rollback for zapret: Observer rollback is
`observer rollback`, not `nixos-rebuild --rollback`.

## Testing all adapters

```bash
ci/observer.sh                 # core + integration + contrib adapter tests
ci/observer.sh --no-contrib    # observer only
bash contrib/pacman/tests/test-adapter.sh
bash contrib/nix/tests/test-adapter.sh
python3 contrib/portage/tests/test_portage_adapter.py
```

Each suite sandboxes its own root (`$HOME`-based or `OBSERVER_*`/`ZAPRET_OBSERVER_*`
variables) and requires no root, no package manager and no systemd.
