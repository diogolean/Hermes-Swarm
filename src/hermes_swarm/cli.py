"""Command line for routing, profile rendering, and local checks."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from hermes_swarm import __version__
from hermes_swarm.doctor import run_checks
from hermes_swarm.profiles import ProfileError, iter_profiles, render_profiles
from hermes_swarm.providers import ProviderCatalogError, load_catalog
from hermes_swarm.router.config import ConfigError, load_settings
from hermes_swarm.inference.errors import InferenceError
from hermes_swarm.inference.registry import list_specs
from hermes_swarm.router.decide import decide
from hermes_swarm.router.escalate import escalate
from hermes_swarm.router.execute import execute_task
from hermes_swarm.hermes_session import SessionError, run_turn
from hermes_swarm.inference.health import check_providers
from hermes_swarm.profile_provider import ProfileProviderError, apply_installed_profiles, probe_profile, read_env_value
from hermes_swarm.router.plan import PlanError, invocation_plan
from hermes_swarm.router.record import record_decision
from hermes_swarm.router.validate import validate_response
from hermes_swarm.secret_scan import scan
from hermes_swarm.secrets import (
    SecretError,
    configured_secret_values,
    evaluate,
    format_inventory,
    secret_availability,
    vault_names,
)
from hermes_swarm.redact import redact
from hermes_swarm.skills import SkillsError, default_manifest, doctor_rows, load_skill, run_skillui, sync_skills
from hermes_swarm.ui_reverse import UiReverseError, estimate_study, list_images, run_study


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="hermes-swarm")
    parser.add_argument("--version", action="version", version=f"hermes-swarm {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    route = sub.add_parser("route", help="choose a provider and model and record the decision")
    _add_task_args(route)
    route.add_argument("--response-file", help="optional JSON response to validate and maybe escalate")
    route.add_argument("--expect-json", action="store_true")

    plan = sub.add_parser("plan", help="print a Hermes CLI plan for a task")
    _add_task_args(plan)

    run = sub.add_parser("run", help="select a model and execute it through the provider adapter")
    _add_task_args(run)
    run.add_argument("--stream", action="store_true")
    run.add_argument("--max-tokens", type=int, default=0)
    run.add_argument("--expect-json", action="store_true")

    session = sub.add_parser("session", help="route a task and run it as a Hermes Agent session")
    _add_task_args(session)
    session.add_argument("--resume", default="")
    session.add_argument("--home", default="")
    session.add_argument("--max-turns", type=int, default=2)
    session.add_argument("--image", default="")
    session.add_argument("--format", default="text", choices=["text", "stream-json"])
    sub.add_parser("health", help="check verified providers without printing credentials")
    profiles_health = sub.add_parser("profile-health", help="fail unless every installed profile can reach deepseek-flash")
    profiles_health.add_argument("--home", required=True)
    profiles_health.add_argument("--secret-file", required=True)
    sub.add_parser("providers", help="list provider adapters and whether each one has been tested")

    validate = sub.add_parser("validate", help="validate a JSON response file")
    validate.add_argument("--response-file", required=True)
    validate.add_argument("--expect-json", action="store_true")

    sub.add_parser("doctor", help="check the checkout and the local Hermes CLI")
    sub.add_parser("render", help="render profile distributions into var/rendered-profiles")
    sub.add_parser("profiles", help="list shipped profiles")
    sub.add_parser("catalog", help="list Hermes provider ids from the pinned catalog")
    sub.add_parser("secret-scan", help="scan the checkout for credential-shaped text")

    secrets = sub.add_parser("secrets", help="check secret names without printing values")
    secrets_sub = secrets.add_subparsers(dest="secrets_command", required=True)
    check = secrets_sub.add_parser("check", help="report missing required secrets by name")
    check.add_argument("--env-file", default="", help="gitignored env file to read in addition to the process environment")
    secrets_sub.add_parser("inventory", help="list variable names, environments, and permissions")
    secrets_sub.add_parser("vault-names", help="print vault variable names, one per line")
    availability = secrets_sub.add_parser("availability", help="report whether a named secret is present")
    availability.add_argument("name")

    skills = sub.add_parser("skills", help="install and inspect pinned skills")
    skills_sub = skills.add_subparsers(dest="skills_command", required=True)
    skills_sync = skills_sub.add_parser("sync", help="install exact manifest commits and link enabled profiles")
    skills_sync.add_argument("--home", default=os.environ.get("HERMES_SWARM_HOME", "/srv/hermes"))
    skills_sync.add_argument("--manifest", default="")
    skills_sync.add_argument("--root", default=os.environ.get("HERMES_SWARM_ROOT", str(Path.cwd())))
    skills_doctor = skills_sub.add_parser("doctor", help="show real SKILL.md paths and git commits")
    skills_doctor.add_argument("--home", default=os.environ.get("HERMES_SWARM_HOME", "/srv/hermes"))
    skills_doctor.add_argument("--manifest", default="")
    skills_doctor.add_argument("--root", default=os.environ.get("HERMES_SWARM_ROOT", str(Path.cwd())))
    skills_doctor.add_argument("--profile", default="")
    skills_doctor.add_argument(
        "--container-home",
        default=os.environ.get("HERMES_CONTAINER_DATA", ""),
        help="also verify skill symlinks resolve under this mount (for example /opt/data)",
    )
    skills_run = skills_sub.add_parser("run", help="run a constrained installed skill tool")
    skills_run.add_argument("name", choices=["skillui"])
    skills_run.add_argument("--input", required=True)
    skills_run.add_argument("--output-name", default="")
    skills_run.add_argument("--home", default=os.environ.get("HERMES_SWARM_HOME", "/srv/hermes"))
    skills_run.add_argument("--root", default=os.environ.get("HERMES_SWARM_ROOT", str(Path.cwd())))
    skills_run.add_argument("--manifest", default="")

    ui = sub.add_parser("ui-reverse", help="describe screenshots and write BUILD.md")
    ui_sub = ui.add_subparsers(dest="ui_command", required=True)
    estimate = ui_sub.add_parser("estimate", help="price a zip or folder without calling a model")
    estimate.add_argument("path")
    estimate.add_argument(
        "--model",
        default="deepseek-v4-pro",
        help="deepseek-flash, deepseek-v4-pro, or gemini-4-hydrogen",
    )
    study = ui_sub.add_parser("run", help="run vision then the plan for a zip or folder")
    study.add_argument("path")
    study.add_argument("--output", default="")
    study.add_argument("--logged-in-from", default="")
    study.add_argument(
        "--model",
        default="deepseek-v4-pro",
        help="deepseek-flash, deepseek-v4-pro, or gemini-4-hydrogen",
    )

    ask = sub.add_parser("ask", help="ask one agent on the canonical HERDZ thread and record the turn")
    ask.add_argument("--profile", required=True, help="agent id, for example research or general")
    ask.add_argument("--model", default="")
    ask.add_argument("--home", default=os.environ.get("HERMES_SWARM_HOME", "/srv/hermes"))
    ask.add_argument("--message", default="")
    ask.add_argument("--stdin", action="store_true", help="read the message from stdin")
    ask.add_argument("--idempotency-key", default="")
    ask.add_argument("--no-record", action="store_true")
    ask.add_argument("--no-history", action="store_true")
    ask.add_argument("--peer-chars", type=int, default=1500)
    ask.add_argument("--url", default="", help="POST /api/ask on this panel origin instead of opening state.db")
    ask.add_argument("--json", action="store_true", dest="as_json")

    history = sub.add_parser("history", help="list conversations or import CLI/API turns")
    history_sub = history.add_subparsers(dest="history_command", required=True)
    history_list = history_sub.add_parser("list", help="print conversation ids, badges, and counts")
    history_list.add_argument("--home", default=os.environ.get("HERMES_SWARM_HOME", "/srv/hermes"))
    history_list.add_argument("--profile", default="")
    history_import = history_sub.add_parser("import", help="copy CLI/API turns into canonical threads (idempotent)")
    history_import.add_argument("--home", default=os.environ.get("HERMES_SWARM_HOME", "/srv/hermes"))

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
        if args.command == "secrets":
            return _secrets(args)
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
        if args.command == "run":
            return _run(args)
        if args.command == "session":
            return _session(args)
        if args.command == "health":
            return _health()
        if args.command == "profile-health":
            return _profile_health(Path(args.home), Path(args.secret_file))
        if args.command == "providers":
            return _providers()
        if args.command == "skills":
            return _skills(args)
        if args.command == "ui-reverse":
            return _ui_reverse(args)
        if args.command == "ask":
            return _ask(args)
        if args.command == "history":
            return _history(args)
    except (ConfigError, ProfileError, ProfileProviderError, ProviderCatalogError, PlanError, SecretError, SkillsError, InferenceError, SessionError, UiReverseError, OSError, json.JSONDecodeError) as exc:
        print("error: " + redact(str(exc), extra=configured_secret_values()), file=sys.stderr)
        return 2
    print(f"error: unknown command {args.command}", file=sys.stderr)
    return 2


def _ask(args: argparse.Namespace) -> int:
    message = args.message
    if args.stdin or not str(message).strip():
        message = sys.stdin.read()
    message = str(message or "").strip()
    if not message:
        print("error: message is required", file=sys.stderr)
        return 2
    if args.profile == "captain-first-mate":
        print("error: agent is not available", file=sys.stderr)
        return 2
    try:
        if args.url:
            result = _ask_http(args, message)
        else:
            result = _ask_local(args, message)
    except Exception as exc:
        print("error: " + redact(str(exc), extra=configured_secret_values()), file=sys.stderr)
        return 2
    if args.as_json:
        print(json.dumps(result))
    else:
        print(result.get("reply") or "")
    return 0


def _ask_http(args: argparse.Namespace, message: str) -> dict:
    import urllib.error
    import urllib.request

    token = _file_secret("HERDZ_ASK_TOKEN")
    if len(token) < 16:
        raise OSError("HERDZ_ASK_TOKEN is not set")
    payload = {
        "agent": args.profile,
        "message": message,
        "model": args.model,
        "idempotency_key": args.idempotency_key,
        "record": not args.no_record,
        "history": not args.no_history,
        "peer_chars": min(int(args.peer_chars), 1500),
    }
    request = urllib.request.Request(
        args.url.rstrip("/") + "/api/ask",
        data=json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=180) as response:
            body = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise OSError(f"ask failed ({exc.code})") from None
    if not isinstance(body, dict):
        raise OSError("ask failed")
    return body


def _ask_local(args: argparse.Namespace, message: str) -> dict:
    import urllib.request

    from hermes_swarm.ask import perform_ask
    from hermes_swarm.bot_ui import AgentDirectory
    from hermes_swarm.profile_provider import resolve_gateway_api_key

    home = Path(args.home)
    directory = AgentDirectory(
        home / "swarm-bot" / "agents.json",
        home / "swarm-bot" / "session-models.json",
        hermes_home=home,
    )
    directory.refresh()
    agent_id = "general" if args.profile in {"", "default", "general"} else args.profile
    agent = directory.agents.get(agent_id)
    if agent is None:
        raise OSError("unknown agent")
    key_file = Path(os.environ.get("HERMES_SWARM_API_KEY_FILE", str(home / "secrets" / "api-server-key")))
    return perform_ask(
        directory,
        home,
        agent,
        message,
        api_base=os.environ.get("HERMES_SWARM_API_BASE", "http://127.0.0.1:8642"),
        api_key=resolve_gateway_api_key(home, key_file),
        opener=urllib.request.urlopen,
        model=args.model,
        idempotency_key=args.idempotency_key,
        record=not args.no_record,
        include_history=not args.no_history,
        peer_chars=min(int(args.peer_chars), 1500),
    )


def _history(args: argparse.Namespace) -> int:
    from hermes_swarm.bot_ui import AgentDirectory
    from hermes_swarm.hermes_transcript import import_external_turns, list_sessions

    home = Path(args.home)
    directory = AgentDirectory(
        home / "swarm-bot" / "agents.json",
        home / "swarm-bot" / "session-models.json",
        hermes_home=home,
    )
    directory.refresh()
    agents = list(directory.agents.values())
    if args.history_command == "import":
        print(json.dumps(import_external_turns(home, agents)))
        return 0
    profile = "" if args.profile in {"", "all", "*"} else args.profile
    rows = list_sessions(home, agent_id=profile or None, agents=agents)
    public = [
        {
            "id": row.get("id"),
            "agent": row.get("agent"),
            "badge": row.get("badge"),
            "message_count": row.get("message_count"),
            "last_activity": row.get("last_activity"),
            "canonical": row.get("canonical"),
            "preview": row.get("preview"),
        }
        for row in rows
    ]
    print(json.dumps(public))
    return 0


def _file_secret(name: str) -> str:
    """Read a key from the process, then a mode-600 file. The value is never printed."""
    current = os.environ.get(name, "").strip()
    if current:
        return current
    home = Path(os.environ.get("HERMES_SWARM_HOME", "/srv/hermes"))
    named = home / "secrets" / name.lower().replace("_", "-")
    if named.is_file():
        from hermes_swarm.secret_files import tighten_secret_file

        tighten_secret_file(named)
        return named.read_text(encoding="utf-8").strip()
    bundled = home / "secrets" / "hermes.env"
    if bundled.is_file():
        prefix = name + "="
        for line in bundled.read_text(encoding="utf-8").splitlines():
            if line.startswith(prefix):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    env_file = home / ".env"
    if env_file.is_file():
        prefix = name + "="
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if line.startswith(prefix):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def _ui_reverse(args: argparse.Namespace) -> int:
    source = Path(args.path)
    jobs = list_images(source)
    chosen = args.model
    print(json.dumps(estimate_study(jobs, reason_model=chosen), indent=2))
    if args.ui_command == "estimate":
        return 0
    destination = Path(args.output) if args.output else source.parent / "ui-reverse-out" / source.stem
    result = run_study(
        source,
        destination,
        gemini_key=_file_secret("GEMINI_API_KEY"),
        deepseek_key=_file_secret("DEEPSEEK_API_KEY"),
        logged_in_from=args.logged_in_from,
        reason_model=chosen,
        method_skill=load_skill(Path(os.environ.get("HERMES_SWARM_HOME", "/srv/hermes")), "ui-reverse", "res"),
    )
    print(json.dumps({
        "build": result["build"],
        "screens": result["screens"],
        "skipped": result["skipped"],
        "reason_model": result["reason_model"],
        "vision_model": result["vision_model"],
    }, indent=2))
    return 0


def _skills(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    manifest = Path(args.manifest).resolve() if args.manifest else default_manifest(root)
    home = Path(args.home).resolve()
    if args.skills_command == "sync":
        rows = sync_skills(home, manifest, root)
        for row in rows:
            print(f"{row['name']}: {row['commit']} {row['path']}")
        return 0
    if args.skills_command == "run":
        generated = run_skillui(home, Path(args.input), args.output_name)
        print(generated)
        return 0
    container_home = Path(args.container_home).resolve() if args.container_home else None
    rows = doctor_rows(home, manifest, args.profile, container_home=container_home)
    for row in rows:
        detail = (
            f"name={row['name']} profile={row['profile']} status={row['status']} "
            f"path={row['path'] or '-'} link_target={row.get('link_target') or '-'} "
            f"first_line={json.dumps(row['first_line'], ensure_ascii=False)} "
            f"git_rev_parse_HEAD={row['sha'] or '-'}"
        )
        if row.get("npm_version"):
            detail += f" npm_version={row['npm_version']} npm_verified={row.get('npm_verified') or '-'}"
        if row["error"]:
            detail += f" error={row['error']}"
        print(detail)
    return 2 if any(row["status"] == "error" for row in rows) else 0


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


def _run(args: argparse.Namespace) -> int:
    settings, decision = _decision_from_args(args)
    del decision
    execution = execute_task(
        args.task,
        settings,
        profile=args.profile,
        economy_bias=_bias(args.profile),
        slot=args.slot,
        provider=args.provider,
        model=args.model,
        stream=args.stream,
        max_tokens=args.max_tokens or None,
        expect_json=args.expect_json,
    )
    print(json.dumps(execution.as_dict(), indent=2))
    return 0 if execution.ok else 1


def _session(args: argparse.Namespace) -> int:
    if not args.profile:
        raise SessionError("--profile is required")
    settings, decision = _decision_from_args(args)
    home = Path(args.home).expanduser() if args.home else None
    image = Path(args.image).expanduser() if args.image else None
    turn = run_turn(
        decision,
        args.task,
        profile=args.profile,
        home=home,
        resume=args.resume,
        image=image,
        max_turns=args.max_turns,
        output_format=args.format,
    )
    record_decision(settings.log_path, decision, task=args.task)
    print(json.dumps(turn.as_dict(), indent=2))
    return 0 if turn.ok else 1


def _health() -> int:
    report = check_providers(os.environ)
    print(json.dumps(report, indent=2))
    called = [item for item in report if item.get("called")]
    if not called:
        return 0
    return 0 if all(item.get("ok") for item in called) else 1


def _profile_health(home: Path, secret_file: Path) -> int:
    import urllib.request

    key = read_env_value(secret_file, "DEEPSEEK_API_KEY")
    names = apply_installed_profiles(home, key)
    failed = False
    for name in names:
        try:
            result = probe_profile(home / "profiles" / name, opener=urllib.request.urlopen)
        except ProfileProviderError as exc:
            print(f"fail {name}: {exc}")
            failed = True
            continue
        print(f"ok {name} {result['model']} {result['reply']}")
    return 1 if failed else 0


def _providers() -> int:
    for spec in list_specs():
        state = "verified" if spec.verified else "declared"
        print(f"{spec.name}\t{state}\t{spec.role}\t{spec.base_url}\t{spec.auth_env}")
    return 0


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


def _secrets(args: argparse.Namespace) -> int:
    if args.secrets_command == "inventory":
        print(format_inventory(), end="")
        return 0
    if args.secrets_command == "vault-names":
        for name in vault_names():
            print(name)
        return 0
    if args.secrets_command == "availability":
        print(json.dumps(secret_availability(args.name), indent=2))
        return 0
    try:
        report = evaluate(env_file=Path(args.env_file) if args.env_file else None)
    except SecretError as exc:
        print("error: " + redact(str(exc), extra=configured_secret_values()), file=sys.stderr)
        return 1
    print(f"environment={report.environment}")
    print(f"runtime={report.runtime}")
    for name in report.configured:
        print(f"configured {name}")
    for name in report.unset_optional:
        print(f"unset {name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
