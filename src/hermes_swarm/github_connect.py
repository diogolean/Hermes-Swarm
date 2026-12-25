"""GitHub device-flow and PAT login for the Captain sandbox.

Tokens stay in mode-0600 host files and Captain's gh config. Public status
never includes a token, PAT, or device_code.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

from hermes_swarm.redact import redact
from hermes_swarm.secret_files import write_secret_text

# Public GitHub CLI OAuth client. Device flow uses this when no HERDZ client is set.
_GH_CLI_CLIENT_ID = "178c6fc778ccc68e1d6a"
_DEVICE_CODE_URL = "https://github.com/login/device/code"
_TOKEN_URL = "https://github.com/login/oauth/access_token"
_API = "https://api.github.com"
_SCOPES = "repo,read:org,workflow"
_USER_CODE = re.compile(r"^[A-Z0-9]{4}-?[A-Z0-9]{4}$")
_LOCK = threading.RLock()
Opener = Callable[..., Any]


class GitHubConnectError(ValueError):
    """A public GitHub connection failure. The message has no secret."""


def _now() -> float:
    return time.time()


def client_id() -> str:
    return (os.environ.get("HERDZ_GITHUB_CLIENT_ID") or _GH_CLI_CLIENT_ID).strip() or _GH_CLI_CLIENT_ID


def secrets_dir(home: Path) -> Path:
    return Path(home) / "secrets"


def token_path(home: Path) -> Path:
    return secrets_dir(home) / "github-oauth.token"


def device_path(home: Path) -> Path:
    return secrets_dir(home) / "github-device.json"


def state_path(home: Path) -> Path:
    return Path(home) / "swarm-bot" / "github-connect.json"


def captain_home() -> Path:
    override = os.environ.get("HERDZ_CAPTAIN_HOME", "").strip()
    if override:
        return Path(override).expanduser()
    return Path("/srv/hermes/captain-home")


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _write_public(home: Path, payload: dict[str, Any]) -> None:
    path = state_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _read_token(home: Path) -> str:
    path = token_path(home)
    if not path.is_file():
        return ""
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _write_token(home: Path, token: str) -> None:
    write_secret_text(token_path(home), token.strip() + "\n")


def _clear_token(home: Path) -> None:
    path = token_path(home)
    try:
        path.unlink()
    except OSError:
        pass


def _clear_device(home: Path) -> None:
    try:
        device_path(home).unlink()
    except OSError:
        pass


def _http_json(url: str, payload: dict[str, str], *, opener: Opener | None = None) -> dict[str, Any]:
    body = urllib.parse.urlencode(payload).encode()
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded"},
    )
    open_url = opener or urllib.request.urlopen
    try:
        with open_url(request, timeout=12) as response:
            raw = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace") if exc.fp else ""
        try:
            data = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            data = {}
        if isinstance(data, dict) and data.get("error"):
            return data
        raise GitHubConnectError(redact(f"GitHub login failed ({exc.code})")[:180]) from None
    except (OSError, urllib.error.URLError, TimeoutError):
        raise GitHubConnectError("GitHub login is unreachable") from None
    try:
        data = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        raise GitHubConnectError("GitHub login returned an unreadable response") from None
    return data if isinstance(data, dict) else {}


def _api_json(path: str, token: str, *, opener: Opener | None = None) -> Any:
    request = urllib.request.Request(
        _API + path,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "User-Agent": "HERDZ-Captain",
        },
    )
    open_url = opener or urllib.request.urlopen
    try:
        with open_url(request, timeout=12) as response:
            raw = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raise GitHubConnectError(redact(f"GitHub API failed ({exc.code})")[:180]) from None
    except (OSError, urllib.error.URLError, TimeoutError):
        raise GitHubConnectError("GitHub API is unreachable") from None
    try:
        return json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        return {}


def _public_status(home: Path, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    saved = _read_json(state_path(home))
    pending = _read_json(device_path(home))
    connected = bool(saved.get("connected"))
    payload = {
        "connected": connected,
        "state": "connected" if connected else ("pending" if pending.get("user_code") else "disconnected"),
        "login": str(saved.get("login") or ""),
        "name": str(saved.get("name") or ""),
        "email": str(saved.get("email") or ""),
        "orgs": list(saved.get("orgs") or []),
        "org_count": int(saved.get("org_count") or len(saved.get("orgs") or [])),
        "source": str(saved.get("source") or ""),
        "author_name": str(saved.get("author_name") or saved.get("name") or ""),
        "author_email": str(saved.get("author_email") or saved.get("email") or ""),
        "trailer_enabled": bool(saved.get("trailer_enabled")),
        "trailer": str(saved.get("trailer") or "Built with HERDZ"),
        "sandbox": str(saved.get("sandbox") or ""),
        "user_code": "",
        "verification_uri": "https://github.com/login/device",
        "interval": 5,
        "expires_in": 0,
        "pat_available": False,
    }
    if pending.get("user_code") and float(pending.get("expires_at") or 0) > _now():
        payload["state"] = "pending" if not connected else payload["state"]
        payload["user_code"] = str(pending.get("user_code") or "")
        payload["verification_uri"] = str(pending.get("verification_uri") or "https://github.com/login/device")
        payload["interval"] = int(pending.get("interval") or 5)
        payload["expires_in"] = max(0, int(float(pending.get("expires_at") or 0) - _now()))
    if extra:
        payload.update(extra)
    blob = json.dumps(payload)
    if "gho_" in blob or "ghp_" in blob or "github_pat_" in blob or "device_code" in blob:
        raise GitHubConnectError("GitHub status refused to include a secret")
    return payload


def _profile(token: str, *, opener: Opener | None = None) -> dict[str, Any]:
    user = _api_json("/user", token, opener=opener)
    if not isinstance(user, dict) or not user.get("login"):
        raise GitHubConnectError("GitHub did not return an account")
    login = str(user.get("login") or "")
    name = str(user.get("name") or login)
    email = str(user.get("email") or "").strip()
    if not email:
        try:
            emails = _api_json("/user/emails", token, opener=opener)
        except GitHubConnectError:
            emails = []
        if isinstance(emails, list):
            primary = next((row for row in emails if isinstance(row, dict) and row.get("primary") and row.get("email")), None)
            verified = next((row for row in emails if isinstance(row, dict) and row.get("verified") and row.get("email")), None)
            chosen = primary or verified
            if chosen:
                email = str(chosen.get("email") or "")
    if not email:
        email = f"{login}@users.noreply.github.com"
    orgs: list[str] = []
    try:
        rows = _api_json("/user/orgs", token, opener=opener)
        if isinstance(rows, list):
            orgs = [str(row.get("login") or "") for row in rows if isinstance(row, dict) and row.get("login")]
    except GitHubConnectError:
        orgs = []
    return {"login": login, "name": name, "email": email, "orgs": orgs, "org_count": len(orgs)}


def _run(argv: list[str], *, input_text: str | None = None, timeout: int = 20, runner=None, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    run = runner or subprocess.run
    return run(argv, input=input_text, capture_output=True, text=True, timeout=timeout, check=False, env=env)


def _sandbox_running(*, runner=None) -> bool:
    try:
        from hermes_swarm.captain import container_running

        return bool(container_running(runner=runner))
    except Exception:
        return False


def _sandbox_exec(args: list[str], *, input_text: str | None = None, runner=None) -> subprocess.CompletedProcess:
    from hermes_swarm.captain import container_name

    argv = ["docker", "exec", "-u", "builder"]
    if input_text is not None:
        argv.append("-i")
    argv.append(container_name())
    argv.extend(args)
    return _run(argv, input_text=input_text, runner=runner, timeout=25)


def _write_local_gh(home_dir: Path, token: str, login: str) -> None:
    config = home_dir / ".config" / "gh"
    config.mkdir(parents=True, exist_ok=True)
    hosts = config / "hosts.yml"
    text = (
        "github.com:\n"
        f"    oauth_token: {token}\n"
        f"    user: {login}\n"
        "    git_protocol: https\n"
    )
    write_secret_text(hosts, text)


def _apply_git_identity(name: str, email: str, trailer_enabled: bool, trailer: str, *, runner=None) -> str:
    sandbox = "offline"
    if _sandbox_running(runner=runner):
        _sandbox_exec(["git", "config", "--global", "user.name", name], runner=runner)
        _sandbox_exec(["git", "config", "--global", "user.email", email], runner=runner)
        _sandbox_exec(["gh", "auth", "setup-git"], runner=runner)
        hook_dir = "/home/builder/.githooks"
        _sandbox_exec(["mkdir", "-p", hook_dir], runner=runner)
        hook = (
            "#!/bin/sh\n"
            "trailer_file=\"$HOME/.herdz-commit-trailer\"\n"
            "if [ -f \"$trailer_file\" ]; then\n"
            "  trailer=$(cat \"$trailer_file\")\n"
            "  if [ -n \"$trailer\" ] && ! grep -Fq \"$trailer\" \"$1\"; then\n"
            "    printf '\\n%s\\n' \"$trailer\" >> \"$1\"\n"
            "  fi\n"
            "fi\n"
        )
        _sandbox_exec(["tee", f"{hook_dir}/prepare-commit-msg"], input_text=hook, runner=runner)
        _sandbox_exec(["chmod", "755", f"{hook_dir}/prepare-commit-msg"], runner=runner)
        _sandbox_exec(["git", "config", "--global", "core.hooksPath", hook_dir], runner=runner)
        if trailer_enabled and trailer:
            _sandbox_exec(["tee", "/home/builder/.herdz-commit-trailer"], input_text=trailer + "\n", runner=runner)
        else:
            _sandbox_exec(["rm", "-f", "/home/builder/.herdz-commit-trailer"], runner=runner)
        sandbox = "ready"
    local = captain_home()
    try:
        local.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env["HOME"] = str(local)
        env["GIT_CONFIG_GLOBAL"] = str(local / ".gitconfig")
        _run(["git", "config", "--global", "user.name", name], runner=runner, env=env)
        _run(["git", "config", "--global", "user.email", email], runner=runner, env=env)
        if sandbox != "ready":
            sandbox = "host"
    except OSError:
        pass
    return sandbox


def apply_credentials(home: Path, token: str, login: str, *, runner=None) -> str:
    if not token:
        raise GitHubConnectError("GitHub is not connected")
    sandbox = "offline"
    if _sandbox_running(runner=runner):
        done = _sandbox_exec(
            ["gh", "auth", "login", "--hostname", "github.com", "--git-protocol", "https", "--with-token"],
            input_text=token + "\n",
            runner=runner,
        )
        if done.returncode != 0:
            _write_local_gh(captain_home(), token, login)
        _sandbox_exec(["gh", "auth", "setup-git"], runner=runner)
        sandbox = "ready"
    _write_local_gh(captain_home(), token, login)
    return sandbox


def start_device_flow(home: Path, *, opener: Opener | None = None) -> dict[str, Any]:
    data = _http_json(
        _DEVICE_CODE_URL,
        {"client_id": client_id(), "scope": _SCOPES},
        opener=opener,
    )
    user_code = str(data.get("user_code") or "").strip().upper()
    device_code = str(data.get("device_code") or "").strip()
    if not user_code or not device_code:
        raise GitHubConnectError("GitHub did not start device login")
    pending = {
        "device_code": device_code,
        "user_code": user_code,
        "verification_uri": str(data.get("verification_uri") or "https://github.com/login/device"),
        "interval": int(data.get("interval") or 5),
        "expires_at": _now() + int(data.get("expires_in") or 900),
    }
    write_secret_text(device_path(home), json.dumps(pending) + "\n")
    return _public_status(home)


def poll_device_flow(home: Path, *, opener: Opener | None = None, runner=None, pat: str = "") -> dict[str, Any]:
    pending = _read_json(device_path(home))
    device_code = str(pending.get("device_code") or "")
    if not device_code:
        return status(home, opener=opener, runner=runner, pat=pat)
    if float(pending.get("expires_at") or 0) <= _now():
        _clear_device(home)
        raise GitHubConnectError("GitHub device login expired")
    data = _http_json(
        _TOKEN_URL,
        {
            "client_id": client_id(),
            "device_code": device_code,
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
        },
        opener=opener,
    )
    error = str(data.get("error") or "")
    if error in {"authorization_pending", "slow_down"}:
        if error == "slow_down":
            pending["interval"] = int(pending.get("interval") or 5) + 5
            write_secret_text(device_path(home), json.dumps(pending) + "\n")
        return _public_status(home, {"state": "pending"})
    if error:
        _clear_device(home)
        raise GitHubConnectError("GitHub device login was denied or expired")
    token = str(data.get("access_token") or "").strip()
    if not token:
        return _public_status(home, {"state": "pending"})
    return finish_login(home, token, source="device", opener=opener, runner=runner)


def finish_login(home: Path, token: str, *, source: str, opener: Opener | None = None, runner=None) -> dict[str, Any]:
    profile = _profile(token, opener=opener)
    _write_token(home, token)
    _clear_device(home)
    sandbox = apply_credentials(home, token, profile["login"], runner=runner)
    saved = _read_json(state_path(home))
    author_name = str(saved.get("author_name") or profile["name"] or profile["login"])
    author_email = str(saved.get("author_email") or profile["email"])
    trailer_enabled = bool(saved.get("trailer_enabled"))
    trailer = str(saved.get("trailer") or "Built with HERDZ")
    sandbox = _apply_git_identity(author_name, author_email, trailer_enabled, trailer, runner=runner) or sandbox
    public = {
        "connected": True,
        "login": profile["login"],
        "name": profile["name"],
        "email": profile["email"],
        "orgs": profile["orgs"],
        "org_count": profile["org_count"],
        "source": source,
        "author_name": author_name,
        "author_email": author_email,
        "trailer_enabled": trailer_enabled,
        "trailer": trailer,
        "sandbox": sandbox,
    }
    _write_public(home, public)
    return _public_status(home)


def apply_pat(home: Path, pat: str, *, opener: Opener | None = None, runner=None) -> dict[str, Any]:
    token = (pat or "").strip()
    if not token:
        raise GitHubConnectError("GITHUB_PAT is not set")
    return finish_login(home, token, source="pat", opener=opener, runner=runner)


def save_author(home: Path, payload: dict[str, Any], *, runner=None) -> dict[str, Any]:
    saved = _read_json(state_path(home))
    name = str(payload.get("author_name") or payload.get("name") or saved.get("author_name") or saved.get("name") or "").strip()
    email = str(payload.get("author_email") or payload.get("email") or saved.get("author_email") or saved.get("email") or "").strip()
    if not name or not email or "@" not in email:
        raise GitHubConnectError("Git author name and email are required")
    trailer_enabled = bool(payload.get("trailer_enabled")) if "trailer_enabled" in payload else bool(saved.get("trailer_enabled"))
    trailer = str(payload.get("trailer") or saved.get("trailer") or "Built with HERDZ").strip() or "Built with HERDZ"
    sandbox = _apply_git_identity(name, email, trailer_enabled, trailer, runner=runner)
    saved.update(
        {
            "author_name": name,
            "author_email": email,
            "trailer_enabled": trailer_enabled,
            "trailer": trailer,
            "sandbox": sandbox,
        }
    )
    _write_public(home, saved)
    return _public_status(home)


def disconnect(home: Path, *, runner=None) -> dict[str, Any]:
    _clear_token(home)
    _clear_device(home)
    if _sandbox_running(runner=runner):
        _sandbox_exec(["gh", "auth", "logout", "--hostname", "github.com"], runner=runner)
    hosts = captain_home() / ".config" / "gh" / "hosts.yml"
    try:
        hosts.unlink()
    except OSError:
        pass
    _write_public(home, {"connected": False, "login": "", "orgs": [], "org_count": 0, "source": ""})
    return _public_status(home)


def status(home: Path, *, opener: Opener | None = None, runner=None, pat: str = "") -> dict[str, Any]:
    token = _read_token(home)
    saved = _read_json(state_path(home))
    source = str(saved.get("source") or ("device" if token else ""))
    if token and saved.get("connected"):
        try:
            apply_credentials(home, token, str(saved.get("login") or ""), runner=runner)
        except Exception:
            pass
    return _public_status(home, {"pat_available": bool(pat.strip()), "source": source})
