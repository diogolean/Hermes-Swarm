# Local Windows development

This repository is developed from a cloud agent and from a normal git clone. The cloud agent cannot see a Windows disk and must not write to one.

## Clone

```powershell
git clone https://github.com/diogolean/hermes-swarm.git
cd hermes-swarm
py -3.11 -m pip install -e ".[dev]"
py -3.11 -m pytest
```

Python 3.11 or newer is required. Use the `py` launcher if `python3` is not on `PATH`.

## Hermes on Windows

Native Windows and WSL2 are both supported by Hermes. The official PowerShell installer is:

```powershell
iex (irm https://hermes-agent.nousresearch.com/install.ps1)
```

The Windows home is `%LOCALAPPDATA%\hermes`. WSL uses `~/.hermes`. Pick one and set `HERMES_HOME` explicitly before `scripts/install-profiles.sh`. Git Bash can run the shell scripts. PowerShell users can run the Python module directly:

```powershell
py -3.11 -m hermes_swarm doctor
py -3.11 -m hermes_swarm profiles
```

## Secrets on Windows

Copy `.env.example` to `.env` and leave every secret empty until a development integration needs one. `.env` is gitignored. The check names a missing variable and does not print a value:

```powershell
Copy-Item .env.example .env
py -3.11 -m hermes_swarm secrets check
```

- Keep SSH private keys in `%USERPROFILE%\.ssh` with the permissions Windows OpenSSH expects. Do not copy them into the repository or into `secrets/`.
- Do not store a staging or production vault secret in the Windows clone.
- If a GUI editor saves `.env` as UTF-16, recreate it as UTF-8. `secrets check` reads the file. A non-empty process variable wins over the file.
- The later setup steps are in [secrets.md](secrets.md).

## Line endings

`.gitattributes` marks text as LF, except PowerShell files. If `core.autocrlf` rewrites shell scripts, set it to `false` for this clone before committing:

```powershell
git config core.autocrlf false
```

That config is local to the clone. Do not force it on other repositories from here.
