# Observer v1 integration test harness

Standard-library-only tests for the Observer v1 contract in `TASK.md` (sections
4–7). No pytest, no root, no network, no systemd: every test allocates a fresh
temporary state root through `observer/core/paths.py:Paths(root, config_root=,
cache_root=, run_root=)` and never touches `/var/lib/zapret`, `/etc/zapret` or
the host firewall.

## Run

```sh
# Full observer CI (core unit tests + integration + CLI smoke + contrib adapters)
ci/observer.sh

# Only this harness, verbose
python3 -W error::ResourceWarning -m unittest \
    observer.tests.test_integration_lifecycle \
    observer.tests.test_integration_lists_health_adapter \
    observer.tests.test_integration_cli \
    observer.tests.test_integration_engine_flow -v

# One module
python3 -m unittest observer.tests.test_integration_lifecycle -v
```

`ci/observer.sh` auto-discovers **every** `observer/tests/test_*.py` (core, launcher,
migration, generation-recovery, integration) — there is no allowlist; a file on
disk that unittest discovery does not collect fails the run. It runs core/launcher
and all integration modules, a discovery-completeness check, a compile check,
CLI smoke and contrib adapter tests. Options: `--unit-only` (skip integration and contrib),
`--no-contrib`, `-v`, and `CI_OBSERVER_PYTHON=python3.11` to pick the
interpreter. The script exits non-zero if any step fails. It also runs
`observer/tests/test_core.py` when present (owned by the core agent) and every
`contrib/*/tests/test-*.sh` and `contrib/*/tests/test_*.py` adapter test it
finds (each adapter test sandboxes itself).

## Files

| File | Scope |
|---|---|
| `_harness.py` | `ObserverTestCase` (temp `Paths`), tree snapshot, file helpers |
| `_fakes.py` | `FakeRef`/`FakeAdapter` for the delivery-adapter contract (test-local; core keeps its own `core.adapter.FakeAdapter`) |
| `test_integration_lifecycle.py` | generation publish/immutability, atomic switch, rollback, interrupted transaction recovery, lock (incl. cross-process), pointer invariants |
| `test_integration_lists_health_adapter.py` | additive user-list merge/idempotency/exclusions/deleted entries, list validation and diff; health `unknown` vs `failed` vs `degraded`; adapter protocol, policy, repeated notification, active-changed refusal |
| `test_integration_engine_flow.py` | engine-level O1/O2 + Z1/Z2 flow with fake adapter and scripted probe: activate → rollback, quarantine, stale expected-active, health decision table, policy/lock exit codes |
| `test_integration_cli.py` | subprocess CLI: `status --json` one object/exit 0, JSON error objects, exit codes 2/3/4/7, diagnostics only on stderr, script entrypoint, `self status` |
| `test_integration_independence.py` | O/Z cycle independence: launcher slot switch/rollback leaves `/var/lib/zapret` byte-identical and never stages Z; engine activate/rollback leaves launcher `observer-current`/`self.json`/slots untouched; repeated Observer notification is a no-op; `status` is read-only (no recovery, tx marker kept, trial not reverted) |
| `test_integration_trial.py` | trial activation (`current.json confirmed=false`), `confirm_ready` promotion, startup failure -> rollback + quarantine (`CandidateRejected` exit 6), explicit `abort_trial`/`rollback` of a trial, crash with unconfirmed Z -> `reverted_trial` on `recover()`, damaged confirmed previous -> exit 7 |

## Expected Observer API (as bound by these tests)

`observer.core.paths.Paths(root, *, config_root, cache_root, run_root)` with
`ensure_base()`, `generations`, `generation_dir(id)`, `current`, `previous`,
`state`, `state_file(*parts)`, `journal`, `transaction`, `lock`, `quarantine`,
`reports`, `report_file(id)`, `staging`, `managed_lists`, `history`, `health`,
`registry`, `profiles`, `user_lists`, `policy_file`, `sources`.

`observer.core.generations`: `GenerationStore(paths, journal).publish(gen_id,
staging_dir, manifest_extra)`, `.build`, `.get`, `.list`, `.remove(id,
protected=())`, `Generation.path/manifest()/verify()/require_valid()/
is_readonly()/file_sha256(rel)/read_pinned()`, `make_gen_id(parts)`,
`normalize_gen_id`, `Candidate`.

`observer.core.hashing`: `hash_tree`, `compare_tree`, `manifest_digest`,
`validate_manifest_hashes`.

`observer.core.lock`: `Journal(path).append(event, **fields)/read(limit)/last(event)`,
`StateLock(path, *, blocking=False, timeout=, poll=)` with `acquire()`,
`release()`, context-manager, `held`; a second writer raises `OpBusy` (exit 3).

`observer.core.tx.Transaction(path)`: `exists()`, `read()`, `write(**fields)`,
`clear()`.

`observer.core.state.StateStore(paths)`: `lock()`, `switch_current(new_id, *,
expected_active=, reason=, previous_id=, mode=)`, `rollback(reason=)`,
`recover()`, `record_confirmation(id, reason=)`, `active_id()`, `previous_id()`,
`snapshot()`, `history(limit=)`, `journal`, `tx`, `generations`.

`observer.core.lists`: `merge_managed_text(user_text, desired, *, source,
excluded_deleted=, provenance=) -> (tekst, added, skipped_excluded,
skipped_present)`, `merge_user_list_file(path, desired, *, source, ..., dry_run=)`,
`validate_list_text(text, *, required=, min_entries=, max_entries=, max_growth=,
previous_count=, name=)`, `parse_list_text`, `managed_entries`, `diff_lists`,
`validate_entry`, `normalize_entry`, `load_list`.

`observer.core.health`: `ProbeResult(status, reason, details)`, `HealthProbe`,
`ScriptedHealthProbe`, `FakeNetworkProbe`, `MediaHealthProbe(fetcher, *,
targets=, service_probe=)`, `LocalServiceProbe(worker_check=, rules_check=)`,
`HealthChecker(paths, probe).run(context)/last()`, `decide(result)` mapping
`ok→healthy`, `unknown→retry`, `degraded→autotune_candidate`, `failed→restore`.

`observer.core.adapter`: `CandidateRef(id, source, version, digest, protocol=1,
path=None, slot=None)`, `LaunchRef`, `DeliveryAdapter` runtime protocol
(`discover`, `retain`, `prepare`, `select(ref, expectedActive)`, `restore`,
`release`), `FakeAdapter(candidates=, active=)`, `Policy(data)` / `Policy.load(paths)`
with `allow(key)` (raises `PolicyDenied` exit 4), `source_allowed(source)`,
`require_source`, `DEFAULT`.

`observer.core.engine.Observer(paths, *, adapter=, probe=, policy=, adapters=,
binding=)`: `status()`, `add_candidate(source, version)`, `test_candidate(id, *,
network_profile=, context=)`, `activate(id, *, expected_active=,
defer_restart=)`, `rollback(reason=)`, `health(context=)`, `confirm`, `pin`,
`unpin`, `history`, `quarantine_info`, `update(check=, lists_only=)`.

`observer.core.errors`: `ObserverError` with `exit_code`/`reason`;
`InvalidRequest(2)`, `OpBusy(3)`, `PolicyDenied(4)`, `InsufficientData(5)`,
`CandidateRejected(6)`, `RecoveryFailed(7)`, `IntegrityError(7)`, `NotFound(2)`.

CLI: `python3 -m observer.cli.main [--json] <command> ...` and
`python3 observer/cli/observer.py status --json`; in `--json` mode stdout is
exactly one JSON object and diagnostics go to stderr.

## Coverage map against TASK.md

| TASK.md section | Test |
|---|---|
| §4 exit codes, JSON stdout, no root for status | `test_integration_cli.py` |
| §4 adapter contract, repeated notification, active changed | `test_integration_lists_health_adapter.py::TestAdapterContract`, `test_integration_engine_flow.py` |
| §4 atomic switch, lock, journal (intent before link, commit after) | `test_integration_lifecycle.py::TestAtomicSwitch` |
| §5.7–5.8 rollback, interrupted transaction, cold start from journal | `test_integration_lifecycle.py::TestRollback`, `TestInterruptedTransaction` |
| §5.8 never delete active/reserved generation | `test_integration_lifecycle.py::test_remove_refuses_protected_generation` |
| §6 lists: additive merge, user comments preserved, exclusion priority, deleted entry not re-added, idempotent, duplicates, scale change | `test_integration_lists_health_adapter.py::TestListMerge` |
| §6 health: 429/no network/auth/expired → `unknown` (retry, no strategy change/quarantine); redirector 200 without media fragment → `degraded`; worker/rules gone → `failed` | `test_integration_lists_health_adapter.py::TestHealthUnknownVsFailure`, `test_integration_engine_flow.py` |
| §1 O1/O2 + Z1/Z2 independence, Z1 PID/state untouched on Observer update, rollback leaves Observer/OS in place | `test_integration_engine_flow.py::TestObserverSlotLifecycle` |

## Notes

* The harness was written against the modules as they landed; failures found
  while writing it (overlayfs rename of a read-only staging dir,
  `manifest.json` counted as an unexpected tree entry, list re-merge wiping
  the managed block, duplicate-entry validation dead code, `--json` only
  accepted before the subcommand, script entrypoint shadowing the `observer`
  package, adapter vs generation identity in `activate`) were reported to the
  core owner and fixed in `observer/core` / `observer/cli`.
* `test_integration_engine_flow.py` registers candidates whose id is
  `<source>-<version>` because that is how the engine derives the id for a
  candidate not returned by `adapter.discover()`.
* `.github/workflows/observer.yml` runs `bash ci/observer.sh -v` on python
  3.11/3.12 on ubuntu-latest, plus a stdlib-only import check.
* Z2 is activated as a trial: `activate()` writes `confirmed=false`, and tests
  that need a confirmed baseline call `confirm()` (or `confirm_ready()`) when the
  engine leaves the trial pending — they never depend on the old confirmed-activation
  behaviour. `status` must not call mutating recovery; recovery happens in
  `recover()` / at the start of mutating commands.
* Resource warnings are treated as errors in `ci/observer.sh`; keep new code
  in tests on the `read_text` / `read_bytes` helpers from `_harness.py`.