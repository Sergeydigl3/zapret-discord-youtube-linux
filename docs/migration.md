# Trial migration from a legacy `/Applications/zapret` install

Observer v1 can import an existing `zapret-discord-youtube-linux` installation
without executing its shell code and without modifying the legacy tree.  This
is the *import* half of the trial migration: the plan is shown first, then an
export produces a new, self-contained directory the operator can inspect before
the first generation is built and tested.  The legacy service remains the
way back until a migrated generation is confirmed.

Implementation: `observer/core/migration.py` (stdlib only).  Tests:
`observer/tests/test_migration.py` (`python3 -W error::ResourceWarning -m
unittest observer.tests.test_migration -v`).  The CLI exposes
`observer migration plan <source> --json` and
`observer migration export <source> <destination> --json`; the functions
return plain dicts ready for `--json`.

## API

```python
from observer.core.migration import plan_migration, export_migration

plan = plan_migration(source)              # -> dict, JSON-serialisable
result = export_migration(source, dest)    # -> dict; writes a NEW directory only
```

### `plan_migration(source)`

`source` is the directory that holds `conf.env` (for the legacy install that is
`/Applications/zapret`).  The call only reads metadata and small regular files.
It raises `observer.core.errors.InvalidRequest` (exit code `2`) for a missing,
non-directory or symlinked source, a symlinked/hard-linked/FIFO `conf.env`, or
any path that escapes the source.  The returned dict:

| Key | Meaning |
|---|---|
| `api` | `1` |
| `ok` | `true` when `problems` is empty |
| `source` | absolute source path |
| `read_only`, `executed` | always `true` / `false`: source was not written, `conf.env` was not sourced |
| `conf` | `present`, `path`, raw `values` (allow-listed keys), `ignored_keys`, `parse_errors` |
| `config` | normalised config: `interface`, booleans `gamefiltertcp`/`gamefilterudp`, `strategy`, `firewall_backend` (default `auto`); `null` if no config could be parsed |
| `strategies` | all `.bat` files found in `custom-strategies/` and matching `general*`/`discord*` files in `zapret-latest/`, each with `name`, `relative_path`, `folder`, `bytes`, `sha256` |
| `selected_strategy` | the strategy named by `conf.env`, with `gamefilter` = whether the `.bat` contains `%GameFilter%`/`%GameFilterTCP%`/`%GameFilterUDP%` |
| `lists` | the legacy user lists (`user-lists/ipset-exclude-user.txt`, `list-general-user.txt`, `list-exclude-user.txt`) with `bytes`, `sha256`, parsed `entries`, `entry_count` |
| `service` | imported init definition (`backend`, `name`, `path`, `relative_path`, `sha256`, `exec_start`) or `null` |
| `gamefilter` | report: legacy `gamefiltertcp`/`gamefilterudp`, mapped `new_fields` (`gamefilter_tcp`, `gamefilter_udp`, `ports_tcp`, `ports_udp`), note, selected strategy |
| `warnings` | non-fatal findings (e.g. skipped symlinked list, `interface=any`, missing service file) |
| `problems` | fatal validation findings; if non-empty `export_migration` refuses to run |

Accepted `conf.env` keys are exactly `interface`, `gamefiltertcp`,
`gamefilterudp`, `strategy`, `firewall_backend`.  Values are validated:
`interface` is a safe interface name or `any`, the two gamefilter fields are
`true`/`false`, `strategy` ends in `.bat` and has a safe basename, and
`firewall_backend` is `auto`, `nftables` or `iptables`.  Unknown keys are
reported under `ignored_keys` and never interpreted; a line with no `=`, a
duplicate key, an empty value or an invalid value becomes a `problem`.  Nothing
is ever passed to a shell: `strategy=$(touch x)` is reported as an invalid
strategy and the file is not launched or sourced.

By default the service definition is searched only inside `source`
(`etc/systemd/system/zapret_discord_youtube.service`, `etc/init.d/...`,
`etc/sv/...`, `etc/dinit.d/...`, `etc/s6/service/...`), so a copied tree is
self-contained.  Pass `plan_migration(source, include_system=True)` to also
look at the host paths `/etc/systemd/system/zapret_discord_youtube.service` and
the other init locations; the file is then read with `lstat`/`O_NOFOLLOW` and
its path arrives as `service.path` while `relative_path` is `null`.  That
opt-in is the only case where a path outside `source` is read.

### `export_migration(source, destination)`

`destination` must be a **new** directory (it may also be an existing empty
directory); it must be outside `source` and outside any tree that resolves
into `source`, and must not itself be a symlink.  The export is built in a
sibling staging directory, each file is fsynced, the staged hashes are verified
against the manifest, and the staging directory is published with one `rename`.
On any failure the staging directory is removed and `destination` is left
absent or untouched.  A non-empty destination is refused with
`InvalidRequest(reason="destination_not_empty")` — existing content is never
overwritten or merged.

Returned dict: `api`, `ok`, `source`, `destination`, `files` (relative path,
`sha256`, `bytes`), `manifest` (`path`, `sha256`, `bytes`), `plan`, `warnings`,
`read_only`.  The exported layout:

```text
<destination>/
  config/config.json          parsed normalised config + gamefilter report
  user-lists/<name>.txt       byte-for-byte copies of the three user lists
  custom-strategies/*.bat     copies of custom strategies
  zapret-latest/*.bat         copies of the general*/discord* strategy files
  service/legacy-<init>.unit  imported service definition, when one was found
  report/migration.json       full plan + file list + notes
  manifest.json               kind=legacy-migration-export, file hashes
```

Source files are only read.  Base lists from `zapret-latest/lists/` are
intentionally **not** copied: the Observer replaces the base list as a whole,
while the legacy user lists and custom strategies are imported as user data.

### Safety rules

- `conf.env` is parsed as text; it is never sourced, evaluated or passed to a
  shell.  Its command strings are not run.
- Any symlink in the source path (the source root, `conf.env`, a strategy, a
  list, or a directory component such as `user-lists`) is refused or skipped:
  a symlinked source root or `conf.env` raises `InvalidRequest` with
  `reason="symlink_rejected"`, while symlinked lists/strategies and a symlinked
  `user-lists` directory are omitted from the plan with a warning.
- Hard-linked files (`st_nlink > 1`), FIFOs, sockets, devices and oversized
  files are refused or skipped.  The legacy `user-lists/*` files are created as
  hard links to `zapret-latest/lists/*` by the old setup script, so on a real
  install they are reported as `skipped hard-linked user list`; copy the
  content explicitly after review if you need it (see Limitations).
- File contents are read with `O_NOFOLLOW` and size limits.
- No network, no package manager, no `sudo`, no systemd/init calls and no writes
  outside `destination` (plus its staging sibling during the export).
- The export never creates or switches an Observer generation, never writes
  `/var/lib/zapret`, `/etc/zapret` or `/Applications/zapret`, and never stops
  or starts a service.

### Typical use

```bash
# 1. Inspect first (no writes):
PYTHONPATH=. python3 -c "import json; from observer.core.migration import plan_migration; print(json.dumps(plan_migration('/Applications/zapret'), indent=2))"

# 2. Export into a new directory, as a trial import:
PYTHONPATH=. python3 -c "import json; from observer.core.migration import export_migration; print(json.dumps(export_migration('/Applications/zapret', '/var/tmp/zapret-migration'), indent=2))"
```

The CLI is wired and takes positional arguments:
`observer migration plan <source> --json` and
`observer migration export <source> <destination> --json`.  `InvalidRequest`
maps to exit code `2` and a JSON error object; `export_migration` returns
non-zero for an unsafe/invalid plan or destination.

## From export to a first generation

1. Review `report/migration.json`, `config/config.json` and the `gamefilter`
   mapping (`gamefiltertcp`/`gamefilterudp` -> `gamefilter_tcp`/`gamefilter_udp`
   and the TCP/UDP ports; defaults mirror `GAME_FILTER_PORTS=1024-65535` and
   `GAME_FILTER_OFF_PORTS=12` from `src/lib/constants.sh`).
2. Run the strategy test protocol for the candidate (`observer candidate add`
   / `candidate test` once the CLI wiring and manifest source are available);
   the export is input to that step, not a generation itself.
3. Activate only after the test passes (`observer activate <ID>`) and keep the
   legacy service available as the rollback path; never run two services on the
   same queue number.

## Limitations and preconditions

- **Not a live cutover.** The functions do not install units, touch firewall
   rules, start/stop services, or create/activate an Observer generation.  The
   CLI wrapper and the generation build from this export are separate pieces.
- **Hard-linked legacy user lists are skipped** because the old setup script
   links them to `zapret-latest/lists/*` (`ln -f`); that is reported in
   `warnings`.  To import them, copy their content explicitly after review, or
   adjust the legacy tree before migration.
- **The service definition lookup is best-effort and read-only.**  The unit is
   copied for reference only; no unit is installed, renamed or enabled.
- **Only the documented user lists are imported** (`ipset-exclude-user.txt`,
   `list-general-user.txt`, `list-exclude-user.txt`).  Base lists are not
   imported by design; other legacy list files are not discovered.
- **No signature/trust validation** happens here: the export is whatever the
   source tree contains.  Signature, archive and sandbox validation belong to
   the Observer candidate test protocol.
- **Single O_NOFOLLOW read policy:** a path component swapped concurrently by
   another process can race with the check; the export never writes to the
   source, and a re-check is done by hash verification before publishing the
   destination.
- **Tests do not start any service and use temporary source trees**; no
   package manager, sudo or host mutation is involved.
