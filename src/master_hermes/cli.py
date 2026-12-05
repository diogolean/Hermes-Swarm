"""Command line for routing, profile rendering, and local checks."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from master_hermes import __version__
from master_hermes.doctor import run_checks
from master_hermes.profiles import ProfileError, iter_profiles, render_profiles
from master_hermes.providers import ProviderCatalogError, load_catalog
from master_hermes.router.config import ConfigError, load_settings
from master_hermes.router.decide import decide
from master_hermes.router.escalate import escalate
from master_hermes.router.plan import PlanError, invocation_plan
from master_hermes.router.record import record_decision
from master_hermes.router.validate import validate_response
from master_hermes.secret_scan import scan


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="master-hermes")
    parser.add_argument("--version", action="version", version=f"master-hermes {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    route = sub.add_parser("route", help="choose a provider and model and record the decision")
    _add_task_args(route)
    route.add_argument("--response-file", help="optional JSON response to validate and maybe escalate")
    route.add_argument("--expect-json", action="store_true")

    plan = sub.add_parser("plan", help="print a Hermes CLI plan for a task")
    _add_task_args(plan)

    validate = sub.add_parser("validate", help="validate a JSON response file")
    validate.add_argument("--response-file", required=True)
    validate.add_argument("--expect-json", action="store_true")

    sub.add_parser("doctor", help="check the checkout and the local Hermes CLI")
    sub.add_parser("render", help="render profile distributions into var/rendered-profiles")
    sub.add_parser("profiles", help="list shipped profiles")
    sub.add_parser("catalog", help="list Hermes provider ids from the pinned catalog")
    sub.add_parser("secret-scan", help="scan the checkout for credential-shaped text")

    args = parser.parse_args(argv)
    try:
        if args.command == "doctor":
            return _doctor()
        if args.command == "profiles":
            return _profiles()
        if args.command == "catalog":
            return _catalog()
        if args.command == "secret-scan":
            return _secret_scan()
        if args.command == "render":
            target = render_profiles(load_settings())
            print(target)
            return 0
        if args.command == "validate":
            return _validate(Path(args.response_file), expect_json=args.expect_json)
        if args.command == "route":
            return _route(args)
        if args.command == "plan":
            return _plan(args)
    except (ConfigError, ProfileError, ProviderCatalogError, PlanError, OSError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"error: unknown command {args.command}", file=sys.stderr)
    return 2


def _add_task_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--task", required=True)
    parser.add_argument("--profile", default="")
    parser.add_argument("--slot", default="", choices=["", "economy", "strong", "specialist"])
    parser.add_argument("--provider", default="")
    parser.add_argument("--model", default="")


def _bias(profile_name: str) -> str:
    if not profile_name:
        return ""
    for profile in iter_profiles():
        if profile.name == profile_name:
            return profile.economy_bias
    raise ProfileError(f"unknown profile {profile_name!r}")


def _decision_from_args(args: argparse.Namespace):
    settings = load_settings()
    decision = decide(
        args.task,
        settings,
        profile=args.profile,
        economy_bias=_bias(args.profile),
        slot=args.slot,
        provider=args.provider,
        model=args.model,
    )
    return settings, decision


def _route(args: argparse.Namespace) -> int:
    settings, decision = _decision_from_args(args)
    validation = None
    if args.response_file:
        payload = json.loads(Path(args.response_file).read_text(encoding="utf-8"))
        validation = validate_response(payload, expect_json=args.expect_json)
        nxt = escalate(
            args.task,
            settings,
            decision,
            validation,
            profile=args.profile,
            economy_bias=_bias(args.profile),
        )
        record_decision(settings.log_path, decision, task=args.task, validation=validation)
        if nxt is not None:
            record_decision(settings.log_path, nxt, task=args.task, validation=validation)
            decision = nxt
    else:
        record_decision(settings.log_path, decision, task=args.task)
    print(json.dumps(decision.as_dict(), indent=2))
    return 0 if decision.status == "selected" else 1


def _plan(args: argparse.Namespace) -> int:
    _settings, decision = _decision_from_args(args)
    if not args.profile:
        raise PlanError("--profile is required")
    plan = invocation_plan(decision, args.task, profile=args.profile)
    print(json.dumps(plan, indent=2))
    return 0


def _validate(path: Path, *, expect_json: bool) -> int:
    payload = json.loads(path.read_text(encoding="utf-8"))
    result = validate_response(payload, expect_json=expect_json)
    print(json.dumps(result.as_dict(), indent=2))
    return 0 if result.ok else 1


def _doctor() -> int:
    checks = run_checks()
    failed = False
    for check in checks:
        mark = "ok" if check.ok else "fail"
        print(f"{mark:4} {check.name}: {check.detail}")
        failed = failed or not check.ok
    return 1 if failed else 0


def _profiles() -> int:
    for profile in iter_profiles():
        print(f"{profile.name}\t{profile.version}\tbias={profile.economy_bias or '-'}\t{profile.description}")
    return 0


def _catalog() -> int:
    catalog = load_catalog()
    print(f"# Hermes {catalog.hermes_version}")
    for entry in catalog.providers:
        alias = f" aliases={','.join(entry.aliases)}" if entry.aliases else ""
        print(f"{entry.name}{alias}")
    return 0


def _secret_scan() -> int:
    findings = scan()
    if not findings:
        print("ok no credential-shaped text")
        return 0
    for finding in findings:
        print(finding)
    return 1


if __name__ == "__main__":
    sys.exit(main())
