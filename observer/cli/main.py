"""Observer v1 command line interface.

Equivalent to running ``observer/cli/observer.py`` directly.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from observer.core import API_VERSION
from observer.core.adapter import FakeAdapter, Policy
from observer.core.engine import Observer
from observer.core.launcher import ObserverLauncher
from observer.core.migration import plan_migration, export_migration
from observer.core.errors import InvalidRequest, ObserverError
from observer.core.paths import Paths
from observer.core.util import Diagnostics


def _add_common(subparser):
    """Global options are also accepted after the subcommand (observer status --json)."""
    subparser.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                           help="emit one JSON object on stdout")
    subparser.add_argument("--root", default=argparse.SUPPRESS,
                           help="state root (default /var/lib/zapret or OBSERVER_STATE_ROOT)")
    return subparser


def build_parser():
    parser = argparse.ArgumentParser(
        prog="observer",
        description="Observer v1: external zapret version observer (stdlib only).",
        add_help=True,
    )
    parser.add_argument("--root", help="state root (default /var/lib/zapret or OBSERVER_STATE_ROOT)")
    parser.add_argument("--json", action="store_true", help="emit one JSON object on stdout")
    sub = parser.add_subparsers(dest="command")

    _add_common(sub.add_parser("status", help="show observer, zapret and health state"))

    update = _add_common(sub.add_parser("update", help="check sources or run the update loop"))
    update.add_argument("--check", action="store_true", help="only check sources")
    update.add_argument("--lists-only", action="store_true", help="freeze engine/strategies, merge lists only")

    candidate = _add_common(sub.add_parser("candidate", help="manage candidate generations"))
    csub = candidate.add_subparsers(dest="candidate_command")
    cadd = _add_common(csub.add_parser("add", help="stage a generation from an allowed source"))
    cadd.add_argument("--source", required=True)
    cadd.add_argument("--version", required=True)
    ctest = _add_common(csub.add_parser("test", help="run validation protocol for a generation"))
    ctest.add_argument("id")
    ctest.add_argument("--profile", default="default")
    _add_common(csub.add_parser("list", help="list generations"))
    crm = _add_common(csub.add_parser("remove", help="remove an unused generation"))
    crm.add_argument("id")

    activate = _add_common(sub.add_parser("activate", help="activate a tested generation"))
    activate.add_argument("id")
    activate.add_argument("--expected-active", default=None)
    confirm = _add_common(sub.add_parser("confirm", help="promote the active trial after readiness"))
    confirm.add_argument("id", nargs="?")
    confirm.add_argument("--timeout", type=float, default=5.0)
    abort = _add_common(sub.add_parser("abort-trial", help="abort an unconfirmed trial"))
    abort.add_argument("id", nargs="?")
    abort.add_argument("--reason", default="operator_abort")
    recover = _add_common(sub.add_parser("recover", help="recover an interrupted transaction"))
    recover.add_argument("--keep-trial", action="store_true")

    _add_common(sub.add_parser("rollback", help="return to the previous confirmed generation"))
    _add_common(sub.add_parser("health", help="probe the working instance"))
    autotune = _add_common(sub.add_parser("autotune", help="compare compatible strategies"))
    autotune.add_argument("--dry-run", action="store_true", default=False)
    autotune.add_argument("--profile", default=None)

    listed = _add_common(sub.add_parser("lists", help="user list management"))
    lsub = listed.add_subparsers(dest="lists_command")
    _add_common(lsub.add_parser("diff", help="show list provenance and pending additions"))
    _add_common(lsub.add_parser("merge", help="append missing base entries to the user list"))
    _add_common(lsub.add_parser("check", help="validate the current effective list"))

    hist = _add_common(sub.add_parser("history", help="show switch history"))
    hist.add_argument("--limit", type=int, default=50)

    pin = _add_common(sub.add_parser("pin", help="pin a generation against automatic replacement"))
    pin.add_argument("id")
    _add_common(sub.add_parser("unpin", help="return to automatic mode"))

    self_cmd = _add_common(sub.add_parser("self", help="manage the Observer launcher slot"))
    self_sub = self_cmd.add_subparsers(dest="self_command")
    _add_common(self_sub.add_parser("status", help="show active Observer slot"))
    self_rollback = _add_common(self_sub.add_parser("rollback", help="return to previous Observer slot"))
    self_rollback.add_argument("--previous", default=None)
    self_select = _add_common(self_sub.add_parser("select", help="select and self-test an Observer slot"))
    self_select.add_argument("slot")
    self_cand = _add_common(self_sub.add_parser("candidate", help="stage a packaged Observer slot"))
    self_cand.add_argument("path")
    self_cand.add_argument("--version", default="")
    migration = _add_common(sub.add_parser("migration", help="inspect or export a legacy installation"))
    msub = migration.add_subparsers(dest="migration_command")
    mplan = _add_common(msub.add_parser("plan", help="inspect legacy config without executing it"))
    mplan.add_argument("source")
    mexport = _add_common(msub.add_parser("export", help="export a parsed legacy snapshot"))
    mexport.add_argument("source")
    mexport.add_argument("destination")
    return parser


def _argv_json(argv):
    return "--json" in argv


def _make_observer(args, argv):
    paths = Paths(args.root)
    adapters = {}
    binding = {}
    try:
        from observer.cli import _bindings  # type: ignore
        binding.update(_bindings.get_binding(paths))
        adapters.update(_bindings.get_adapters(paths))
    except Exception:
        pass
    if not adapters:
        adapters["fake"] = FakeAdapter()
    observer = Observer(paths, adapters=adapters, binding=binding)
    return observer


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    want_json = _argv_json(argv)
    parser = build_parser()
    json_mode = want_json
    diag = Diagnostics(sys.stderr)
    try:
        args = parser.parse_args(argv)
        if args.json:
            json_mode = True
        if not args.command:
            raise InvalidRequest("a command is required", reason="missing_command")
        observer = _make_observer(args, argv)
        payload = dispatch(observer, args)
        if json_mode:
            sys.stdout.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")
        else:
            sys.stdout.write(render_text(payload) + "\n")
        return 0
    except ObserverError as exc:
        if json_mode:
            sys.stdout.write(json.dumps({
                "api": API_VERSION, "ok": False, "error": exc.message,
                "reason": getattr(exc, "reason", "error"),
            }, ensure_ascii=False, sort_keys=True) + "\n")
        diag.error("%s", exc.message)
        return exc.exit_code
    except SystemExit:
        raise
    except BrokenPipeError:
        return 0
    except Exception as exc:  # never leak a traceback into --json stdout
        if json_mode:
            sys.stdout.write(json.dumps({
                "api": API_VERSION, "ok": False, "error": str(exc), "reason": "internal_error",
            }, ensure_ascii=False, sort_keys=True) + "\n")
        diag.error("internal error: %s", exc)
        return 1


def dispatch(observer, args):
    if args.command == "status":
        return observer.status()
    if args.command == "update":
        return observer.update(check=args.check, lists_only=args.lists_only)
    if args.command == "candidate":
        if args.candidate_command == "add":
            return observer.add_candidate(args.source, args.version)
        if args.candidate_command == "test":
            return observer.test_candidate(args.id, network_profile=args.profile)
        if args.candidate_command == "list":
            return {"api": API_VERSION, "generations": [g.to_dict() for g in observer.state.generations.list()]}
        if args.candidate_command == "remove":
            observer.state.generations.remove(args.id, protected=(observer.state.active_id(), observer.state.previous_id()))
            return {"api": API_VERSION, "removed": args.id}
        raise InvalidRequest("candidate subcommand is required", reason="missing_subcommand")
    if args.command == "activate":
        return observer.activate(args.id, expected_active=args.expected_active)
    if args.command == "confirm":
        return observer.confirm_ready(args.id, timeout=args.timeout)
    if args.command == "abort-trial":
        return observer.abort_trial(args.id, reason=args.reason)
    if args.command == "recover":
        return observer.recover(revert_trial=not args.keep_trial)
    if args.command == "rollback":
        return observer.rollback()
    if args.command == "health":
        return observer.health()
    if args.command == "autotune":
        return observer.autotune(dry_run=bool(args.dry_run), network_profile=args.profile)
    if args.command == "lists":
        if args.lists_command == "diff":
            return observer.lists_diff()
        if args.lists_command == "merge":
            return {"api": API_VERSION, "merged": observer._merge_user_lists(
                observer._selector(), source="lists-merge", dry_run=False)}
        if args.lists_command == "check":
            from observer.core.lists import validate_list_text
            text = _read_effective(observer)
            problems = validate_list_text(text, name="effective.txt")
            return {"api": API_VERSION, "ok": not problems, "problems": problems}
        raise InvalidRequest("lists subcommand is required", reason="missing_subcommand")
    if args.command == "history":
        return observer.history(limit=args.limit)
    if args.command == "pin":
        return observer.pin(args.id)
    if args.command == "unpin":
        return observer.unpin()
    if args.command == "migration":
        if args.migration_command == "plan":
            return plan_migration(args.source)
        if args.migration_command == "export":
            return export_migration(args.source, args.destination)
        raise InvalidRequest("migration subcommand is required", reason="missing_subcommand")
    if args.command == "self":
        launcher = ObserverLauncher(observer.paths)
        if args.self_command == "status":
            return launcher.self_status()
        if args.self_command == "candidate":
            return launcher.self_candidate(args.path, args.version)
        if args.self_command == "select":
            return launcher.self_select(args.slot)
        if args.self_command == "rollback":
            return launcher.self_rollback()
        raise InvalidRequest("self subcommand is required", reason="missing_subcommand")
    raise InvalidRequest("unknown command: %s" % args.command, reason="unknown_command")


def _read_effective(observer):
    from observer.core.lists import load_list
    return load_list(os.path.join(observer.paths.user_lists, "effective.txt"))


def render_text(payload):
    lines = []
    for key in sorted(payload):
        value = payload[key]
        if isinstance(value, (str, int, float, bool)) or value is None:
            lines.append("%s: %s" % (key, value))
        else:
            lines.append("%s: %s" % (key, json.dumps(value, ensure_ascii=False, sort_keys=True)))
    return "\n".join(lines)


if __name__ == "__main__":
    sys.exit(main())
