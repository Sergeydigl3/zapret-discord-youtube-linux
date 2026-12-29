# Observer v1 — user and developer documentation

Observer v1 is an external version observer for **zapret-discord-youtube-linux**.
It is not a package manager: it never resolves OS dependencies and never runs
system package updates. The three supported delivery platforms are **Portage
(Gentoo), pacman (Arch) and Nix**. Anything else is out of scope for v1.

Normative design: [TASK.md](../TASK.md) and [PLAN-observer-immutable.md](../PLAN-observer-immutable.md).
Where this document and those files disagree, they win; sections marked
**Assumption** are not yet decided.

## 1. Architecture in one page

```text
system package manager  --> delivers ONLY an Observer candidate (never zapret)
        |  (Portage slot / pacman hook / Nix profile generation)
        v
/var/lib/zapret-observer/  dedicated Observer slot, launcher pointer, trial journal
        |
        v
observer  (candidate) -- self-test --> launcher switches observer slot on success

observer  --> downloads + verifies manifest --> builds a zapret generation
          --> runs the test protocol (isolated) --> activate
          --> watch window --> confirm, or roll back to the previous generation
```

Two independent updates:

- **Observer update:** the OS package manager delivers a new Observer candidate.
  The running Observer and the running zapret stay untouched. Only after the
  launcher verifies provenance, API compatibility, self-test and readiness on
  a copy of state does it hand over exclusive control (`observer self rollback`
  is the escape hatch).
- **zapret update:** only the Observer proposes a new generation of engine,
  Linux adapter, strategies, configuration and effective lists. The package
  manager never touches zapret.

Example from the design: O1 is running and manages Z1. The OS delivers O2; O2
fails its self-test. O1 keeps managing Z1, Z1's PID does not change. If O2 is
accepted and a later Z2 fails, Z1 is restored while O2 and the OS stay in place.

### Ownership

| Path | Owner | Notes |
|---|---|---|
| `/Applications/zapret/` | read-only in the target image | Stable launcher; never rewritten, remounted or given mutable symlinks inside. On the source host it is still writable; safe handling is described in §3. |
| `/var/lib/zapret-observer/` | launcher / adapter | Observer slot choice, launcher pointer (`observer-current`), trial journal, notifications. The launcher is independent of any candidate and updates separately. |
| `/var/lib/zapret/generations/<id>/` | Observer | Immutable snapshot of engine, launch adapter, strategy, settings and effective lists with hashes (`bin/`, `adapter/`, `strategies/`, `config/`, `lists/`, `meta/`, `manifest.json`). |
| `/var/lib/zapret/current`, `previous`, `state/` | Observer | Launch pointer, confirmed and previous generation, transaction journal, quarantine, network profiles. **Never owned by a system package.** |
| `/etc/zapret/` | administrator | Policy (`observer.json`), trust keys, manual lists (`user-lists/`). Autocompletions live separately in `/var/lib/zapret/managed-lists/`. |
| `/var/cache/zapret/`, `/run/zapret/` | disposable | Download cache and transient locks. Starting a confirmed version does not need the cache. |

The zapret state root is `/var/lib/zapret` (overridable for tests with
`OBSERVER_STATE_ROOT`, `OBSERVER_CONFIG_ROOT`, `OBSERVER_CACHE_ROOT`,
`OBSERVER_RUN_ROOT`; `OBSERVER_NO_SERVICE=1` disables service calls).

## 2. Install and first run

The CLI is standard-library Python 3 and runs directly from a checkout, so
nothing has to be installed to evaluate it:

```bash
cd /tmp/zapret-linux-upstream
PYTHONPATH=. python3 -m observer.cli.main --help
# or the executable script
python3 observer/cli/observer.py --help
```

Platform adapters (sources and commands in [contrib/README.md](../contrib/README.md)):

- **Portage:** add `contrib/portage` as an overlay, then
  `emerge --ask net-misc/zapret-observer`. Each release installs into its own
  full-version `SLOT` path (`/usr/libexec/zapret-observer/portage/<version>/`)
  and the ebuild only notifies the launcher; it never selects or restarts
  anything. `<slot>/observer --version` reports the slot's version for the
  launcher self-test.
- **pacman:** build `contrib/pacman` with `makepkg -si`. The package installs
  the pkgdir candidate payload, the six-operation adapter and a PostTransaction
  hook that only notifies the launcher.
- **Nix:** `nix profile install .#zapret-observer` from `contrib/nix`, or
  `nixos-rebuild switch --flake .#host` / `home-manager switch` with the
  `zapret-observer` module (`services.zapret-observer.enable = true`). The
  module ships the CLI (`zapret-observer`) and the adapter
  (`zapret-observer-nix-adapter`); see [contrib/README.md](../contrib/README.md).

First start: Observer creates `/var/lib/zapret` and `/var/lib/zapret-observer`
skeletons, checks the manifest, builds the first generation and runs its test
protocol. With no active generation, `status --json` reports
`"reason": "not_initialized"` (health `unknown`, null `zapret` fields); if the
trusted source is unreachable and no snapshot exists, no firewall rules are
installed.

After the first run, zapret boots from the last confirmed local snapshot even if
the Observer is not running and the source is unreachable.

### Configuration

`/etc/zapret/observer.json` is the administrator policy (all keys optional; an
absent file means the defaults below; a malformed file denies all mutations):

```json
{
  "allow_activate": true,
  "allow_rollback": true,
  "allow_update": true,
  "allow_pin": true,
  "allowed_sources": null,
  "auto_activate": false,
  "require_confirmed_active": true
}
```

`auto_activate` defaults to **false**: an update stages and tests a candidate
but does not switch generations until the operator runs `observer activate`.
`allowed_sources` (when not null) lists the source names the Observer may use.

## 3. Safe use of a root `/Applications`

With an immutable root (`/`, including `/Applications/zapret` mounted or
conceived as read-only):

- Put no mutable state in `/Applications/zapret` and never rewrite, remount or
  replace it from the Observer. The Observer only reads it to migrate an
  existing install (§7).
- All mutable data lives in `/var/lib/zapret`, `/var/lib/zapret-observer`,
  `/etc/zapret`, `/var/cache/zapret` and `/run/zapret`; the Observer package
  itself is installed under `/usr/libexec/zapret-observer/` and is read-only
  after installation.
- On a host where `/Applications/zapret` is still writable, the migration
  reads it without executing its Bash, backs up `conf.env`, lists and unit
  files, and writes the first generation elsewhere; it never modifies the old
  tree. Do not point the Observer at `/Applications/zapret` as a generation
  target.
- A read-only `/Applications` must work with the test suite (the acceptance
  checklist explicitly requires it).

## 4. Interface examples

Reading status needs no root. `--json` prints exactly one JSON object on stdout;
diagnostics go to stderr. `--json` and `--root` work before or after the
subcommand.

```bash
# Status: Observer and zapret are reported separately.  A live trial is shown
# in `trial` while the confirmed pointer stays on the previous generation.
observer status --json
# {"api":1,"adapter":"pacman","observer":{"active":"O1","candidate":"O2"},
#  "zapret":{"active":"Z2","confirmed":"Z1","previous":"Z1",
#            "worker":"running","rules":"ok"},"health":"unknown",
#  "trial":{"active":"Z2","pending":true,"confirmed":false,
#            "previous_confirmed":"Z1"},"recovery_needed":true,
#  "recovery":{"action":"reverted_trial","dry_run":true,"recovered":true},
#  "reason":"rate_limited"}
observer status            # human-readable key: value lines

# Source check without touching the active version.
observer update --check --json

# Same cycle as the timer (stage and test; switch only if policy allows).
observer update --json
# Freeze engine/strategies and merge only the lists.
observer update --lists-only --json

# Candidate lifecycle from an allowed source.
observer candidate add --source pacman --version 1.0.0 --json
observer candidate list --json
observer candidate test <ID> --profile home --json
observer activate <ID> --expected-active Z1 --json   # starts a trial; 6 if ready fails
observer confirm [ID] --timeout 5 --json             # wait for readiness, promote
observer abort-trial [ID] [--reason TEXT] --json     # return to confirmed
observer recover [--keep-trial] --json               # replay/revert interrupted state
observer candidate remove <ID> --json                # never active/previous

# Observation and strategy comparison (no traffic switch).
observer health --json
observer autotune --dry-run --json

# Provenance and audit.
observer lists diff --json
observer lists merge --json
observer lists check --json
observer history --limit 20 --json

# Hold the working snapshot against automatic replacement / release it.
observer pin <ID> --json
observer unpin --json

# Operator rollback of zapret only (OS and Observer stay).
observer rollback --json

# Stable Observer launcher slots (work even when the new Observer is broken).
observer self status --json
observer self candidate <SLOT_DIR> --version <VERSION> --json
observer self select <SLOT> --json
observer self rollback --json

# Trial migration of a legacy install (read-only plan, then export to a NEW dir).
observer migration plan /Applications/zapret --json
observer migration export /Applications/zapret /var/tmp/zapret-migration --json
```

`self`, `migration`, `confirm`, `abort-trial` and `recover` are part of the
current `observer` CLI (`observer --help`).  `self` owns only the Observer
slot/pointer under `/var/lib/zapret-observer`; `migration` only reads the
legacy tree and writes to a new destination (see [migration.md](migration.md)).

### Trial lifecycle (zapret generations)

`activate` switches `current` to the tested generation as an **unconfirmed
trial** (`confirmed=false`, `trial=true`) and reserves the last confirmed
generation.  By default it waits up to ~5 s for the worker/rules to become
ready and only then promotes the trial; with `--expected-active` a changed
active generation is refused (exit `6`).  If readiness fails, the trial is
quarantined (`not_ready`) and the confirmed generation is restored and
restarted (exit `6`).

`observer confirm [ID] --timeout N` polls readiness and promotes the trial; on
timeout the same rollback + quarantine happens (exit `6`).  `observer
abort-trial [ID] --reason ...` returns to the confirmed generation without
waiting.  `observer recover` runs pending recovery: a leftover switch marker or
an unconfirmed trial reverts to the last confirmed generation (`trial.reverted`,
`dropped_trial` when no confirmed generation exists); `--keep-trial` leaves a
live trial alone.  Mutating commands recover a crashed switch before acting,
while read-only `status` only reports `recovery_needed` / `recovery` (dry-run)
and never mutates.

`observer rollback` also works on an unconfirmed trial (returns to the last
confirmed generation); `confirm` only promotes a trial, not an already confirmed
generation (`action: none`).  `observer self rollback` returns the launcher to
the previous Observer slot when its self-test passes; the current launcher
ignores the CLI `--previous` value and uses the recorded previous slot.

### Exit codes

| Code | Meaning |
|---|---|
| `0` | success (`status` returns 0 when the state was read; it does not replace `health`) |
| `2` | bad request, unknown identifier, missing input |
| `3` | operation busy (another mutation holds the lock, or active changed) |
| `4` | policy / permission refusal |
| `5` | insufficient data to decide |
| `6` | candidate rejected or rolled back |
| `7` | recovery failed |

In `--json` mode errors are one object on stdout:
`{"api":1,"ok":false,"error":"...","reason":"..."}`; a diagnostic line goes
to stderr.

## 5. How a candidate is built, tested and confirmed

1. The scheduler checks engine, Linux adapter, strategies and lists
   independently (suggested: 1 day for code, 6 hours for strategies, 3 hours for
   lists, with jitter and backoff after failures). Equal hashes mean no work.
2. An unprivileged fetcher obtains the manifest and checks the trusted-key
   signature, validity period, version number, size, platform and hashes.
   Unsigned upstream is **not** auto-activated; a separately verified signed
   release is required. Local return to a previously confirmed, non-revoked
   version is allowed.
3. In a network-isolated sandbox the archive is checked for path traversal,
   permissions, unexpected executables, static-analysis findings and format
   compatibility, then an offline self-test runs. A separate network test allows
   only fixed control addresses. These checks reduce risk; they do not prove
   the absence of malicious code.
4. Mixed old `nfqws` and incompatible zapret2/Lua strategies are forbidden. The
   manifest lists compatible engine, strategy, list and config formats. Changing
   one component creates a new full generation; files of the running generation
   are never modified.
5. The unprivileged Observer passes only an ID and expected current version to
   a narrow system helper. The helper re-verifies content in the protected
   directory and accepts no arbitrary commands or paths. Downloaded scripts are
   never run as root.
6. Under one lock the intent `Z1 → Z2` is journaled, data is fsynced, and the
   `current` symlink is swapped by atomic rename on the same filesystem. The
   swap does not change the running process: Z2 is started and checked for
   readiness. Only activation restarts zapret; Observer tests and updates never
   do.
7. After the observation window Z2 is confirmed and Z1 becomes the reserve. On
   failure or timeout, Z1's link, process and rules are restored, verified and
   Z2 is quarantined with a reason. After power loss before confirmation, Z1 is
   restored from the journal. Old versions are deleted only outside an active
   transaction and never while active or reserved.

## 6. Lists, health and autotune

**Lists.** The base list is replaced as a whole by a verified version. Manual
additions, manual exclusions and autocompletions are not mixed into the base.
The Observer appends missing entries to a managed block of the user list
(`/etc/zapret/user-lists/effective.txt`, provenance in
`/var/lib/zapret/managed-lists/additions.jsonl`), records source and reason,
and never overrides a manual exclusion. A removed user entry is not re-added
without consent. Original files and comments are preserved. Syntax, duplicates,
empty required lists, unexpected scale of change and the merge result are
validated; on error the previous snapshot stays.

**Health decisions.**

| Observation | Decision |
|---|---|
| Process gone, service should run | restore confirmed instance, verify readiness; do not rotate strategies |
| No network, HTTP 429, auth required, test link expired | `unknown`, back off and retry; never change strategy or quarantine |
| Site opens but video does not arrive | on allowed test material check a non-empty media fragment, type, duration and repeatability, not just HTTP code; compare with a control site and Discord |
| Repeatable degradation with healthy network | compare compatible strategies against the current one in isolation; switch only on stable improvement without regressions; defer if isolation is unavailable |
| Network changed | re-verify the previously successful profile for that network; never publish network id, signed URLs, cookies or viewing history |

`observer health` checks the working instance; `observer autotune --dry-run`
compares compatible generations without switching traffic.

## 7. Migrating an existing `/Applications/zapret` install

The migration is deliberately trial-only and reversible:

1. Back up `conf.env`, lists and the existing unit/service definition.
2. Import configuration **without executing Bash**: the old config is read only
   for allowed values (new parser, not `source`).
3. Produce a report of the legacy `gamefilter` values and the new TCP/UDP fields
   so the operator can confirm the translation.
4. Build the first full generation and run its test protocol.
5. Switch with the old service still revertible; never run two services on the
   same queue number.

Prefer `observer candidate add` + `candidate test` + `activate` over an
unattended switch for the first migrated generation. If anything fails, the
old service remains available and the old tree is untouched.

The implemented import helpers and the exact plan/export JSON are documented in
[migration.md](migration.md) (`plan_migration` / `export_migration`); the CLI
wiring is `observer migration plan|export`.

## 8. Rollback

- **zapret generation:** `observer rollback` restores the previous confirmed
  generation with its lists and strategies. Result:
  `{"action":"rolled_back","active":"<prev>","previous":"<cur>","generation":"<prev>","reason":"rollback","restarted":true}`.
  The OS and Observer are not touched. `previous` is verified first; a damaged
  reserve fails with exit 7 and changes nothing.
- **Observer slot:** `observer self rollback` (launcher command) returns the
  launcher to the previous Observer slot when the new one fails its self-test.
  It must work even if the new Observer is broken.
- **Package manager:** `pacman -R` is *not* a rollback mechanism; Portage slots
  and Nix generations are kept side by side and the launcher chooses the active
  one. `restore(previous)` in an adapter only repoints the adapter's own active
  pointer after re-verification; it never edits `/var/lib/zapret/current`.

## 9. Delivery adapters (Portage, pacman, Nix)

All three implement the same six-operation contract in
`observer/core/adapter.py` (`PROTOCOL_VERSION = 1`):

```text
discover() -> CandidateRef
retain(ref)
prepare(ref) -> LaunchRef
select(ref, expected_active)
restore(previous)
release(ref)
```

`CandidateRef` carries `id, source, version, digest, protocol, path, slot`;
`LaunchRef` adds `launch_path` and `entrypoint`. A ref is a `KEY=VALUE` file
(`id`, `source`, `version`, `hash`, `proto=1`, optional extras) or inline text.
Every adapter CLI accepts `--json` and exits with the §4 codes. Repeated
notification never creates a second launch; `select` refuses (exit 6) if the
active version changed after validation. A package hook only notifies; a missed
notification is caught by the next reconcile. No adapter changes Z1.

| Adapter | How it protects the running Observer and where its code lives |
|---|---|
| **Portage** | Full package version as `SLOT` (`SLOT="${PV}"`, e.g. `1.0.0` → SLOT `1.0.0`, so even `1.0.1` gets its own slot), each installed under `/usr/libexec/zapret-observer/portage/<version>/`. Multiple slots coexist and a patch release never replaces the previous slot. The ebuild only writes a notification and wakes the launcher; the launcher self-tests and atomically switches `/var/lib/zapret-observer/observer-current`. Keep the active slot out of `depclean` by having `net-misc/zapret-observer` in the world set, e.g. `emerge -n net-misc/zapret-observer`; pin a specific active slot with the slot-qualified atom `net-misc/zapret-observer:1.0.0` in `/var/lib/portage/world`. |
| **pacman** | Package `zapret-observer` installs the candidate payload under `/usr/share/zapret-observer/candidate/<id>/` and the adapter/hook under `/usr/libexec/zapret-observer/pacman/`. The PostTransaction hook only queues a notification and sends SIGUSR1 to a verified launcher PID. The verified self-contained copy is staged outside package files (`/var/lib/zapret-observer/staging/<id>`); the active slot is never overwritten. Package removal stops only package-owned units and leaves `/var/lib/zapret` and `/var/lib/zapret-observer` intact. |
| **Nix** | Candidate is a separate store path with its dependencies (`/nix/store/<hash>-...`). The dedicated Observer profile `/var/lib/zapret-observer/nix/profile` keeps generations (`profile-<n>-link`); GC roots keep candidate and reserve alive (`gc-roots/candidate-<id>`, `reserve-<id>`, with `nix store add-root --indirect --realise` when nix is available). Switching only that profile never touches `/nix/var/nix/profiles/system` and never runs `nixos-rebuild --rollback` for zapret. |

Commands for the adapters (from the contributor tree) are in
[contrib/README.md](../contrib/README.md).

## 10. Unresolved design assumptions

These are open in the design and are called out so nobody treats them as
settled:

- **Trust keys and revocation:** key owners, revocation rules, and who signs
  the manifest (TASK §7, pre-release item).
- **Activation window and restart policy:** a plain `observer activate` waits
  ~5 s for readiness before promoting or rolling back a trial, while
  `observer confirm --timeout N` uses N (default 5 s); the longer observation
  window, restart limits and non-systemd behaviour are still not fully
  specified.
- **Init support / production bindings:** the CLI binds `systemctl` calls to
  the legacy unit `zapret_discord_youtube`, not `zapret.service`; missing
  `systemctl` leaves service health unknown.  Adapter selection is controlled by
  `OBSERVER_ADAPTERS` (comma list; default loads all adapters found in the
  checkout/`OBSERVER_ADAPTER_ROOT`, with the first one active by default) and
  `OBSERVER_NO_SERVICE=1` disables service calls.  A missing adapter root still
  falls back to a `fake` adapter in the CLI rather than refusing to run.  The
  canonical `zapret.service`/`zapret-observer.service` units and non-systemd
  launch contract are not present in this tree.
- **Narrow system helper:** exact privilege boundary for the unprivileged
  Observer to request an activation.
- **Launcher/self commands:** `observer self status|candidate|select|rollback`
  now exist in the CLI and manage `/var/lib/zapret-observer` (`observer-current`,
  `self.json`, `slots/`); the self-test executes `<slot>/observer --version` for
  up to 30 s.  Missing pieces: `self rollback` does not honour the CLI
  `--previous` value (it always uses the recorded previous slot), the canonical
  systemd units are still not shipped by this tree, and combined `--json`
  output for `migration plan|export` is produced by the CLI wrapper rather than
  by `plan_migration`/`export_migration` themselves.
- **Nix module:** the module wires a timer and an `update` oneshot; the flake
  and module evaluate under nix-instantiate, but the adapter's
  profile-generation switch and GC roots were exercised only against a
  sandboxed store layout with a fake `nix` binary, not a live `/nix/store`.
- **Portage SLOT granularity:** the full package version is the slot
  (`SLOT="${PV}"`), so every release including patch versions has its own slot
  and path; the design text also mentions `SLOT=0`, and TASK's per-release slot
  wins here. An older slot may still be present until the launcher stops
  pointing at it and `emerge --depclean` removes it.
- **pacman unit snippets** are placeholders (their `ExecStart` is owned by the
  launcher/observer, not the package).
- **Rollback of a non-systemd environment** and the fallback launch contract
  remain to be defined before automatic promotion is enabled.

## 11. Developer notes

- Core: `observer/core/` (`engine.py` state machine, `state.py` store and
  pointers, `generations.py` snapshots, `adapter.py` protocol + `Policy` +
  `FakeAdapter`, `health.py`, `lists.py`, `tx.py` transaction marker,
  `paths.py` layout, `lock.py`, `errors.py` exit-code mapping).
- CLI: `observer/cli/main.py` (`dispatch` and JSON/text rendering),
  `observer/cli/observer.py` (executable entry point),
  `observer/cli/_bindings.py` (production adapter/service bindings).
- Production bindings: the CLI loads delivery adapters from the checkout's
  `contrib/{portage,pacman,nix}` paths (or `OBSERVER_ADAPTER_ROOT/<name>/adapter.py`
  with classes `Adapter`, `PacmanAdapter`, `NixAdapter`).  `OBSERVER_ADAPTERS`
  limits the set (comma-separated); with none configured all discovered
  adapters are loaded and the first (`portage`, then `pacman`, then `nix`) is
  the engine's default for `update`.  A missing path or import failure is
  skipped; if nothing is available the CLI still creates a `fake` adapter (so
  status reports `adapter: fake` and `update --check` reports no candidate)
  rather than failing loudly.  Without `systemctl`, `worker`/`rules` are
  reported from generation metadata or as unknown/not_running.
- Tests: `observer/tests/test_*.py` (including `test_launcher.py`,
  `test_migration.py`, `test_production_bindings.py`, `test_integration_trial.py`);
  adapter suites in `contrib/*/tests/`; run everything with `ci/observer.sh`
  (`--unit-only`, `--no-contrib`, `-v`). The harness uses an isolated temporary
  state root and never touches the host store.
- Isolation knobs: `OBSERVER_STATE_ROOT`, `OBSERVER_CONFIG_ROOT`,
  `OBSERVER_CACHE_ROOT`, `OBSERVER_RUN_ROOT`, `OBSERVER_NO_SERVICE`,
  `OBSERVER_LAUNCHER_STATE_ROOT`, `OBSERVER_ADAPTERS`, `OBSERVER_ADAPTER_ROOT`;
  adapters add `ZAPRET_OBSERVER_*` variables (see each adapter's `README`/`--help`).
- State layout: `/var/lib/zapret/generations/<id>/`, `current` and `previous`
  relative symlinks, `state/{current.json,previous.json,journal.jsonl,history.json,
  transaction.json,lock,reports/<id>.json,quarantine/<id>.json,health.json}`,
  `staging/`, `managed-lists/additions.jsonl`.
- Invariants to preserve in any change: never mutate an active or reserved
  generation; never write `/var/lib/zapret/{current,previous,state}` from an
  adapter; never run downloaded scripts as root; never execute old config files
  with `source`; never publish network identifiers; scheduled stop is not a
  failure; rate limit restarts; never delete foreign firewall rules.
