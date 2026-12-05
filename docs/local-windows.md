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
py -3.11 -m master_hermes doctor
py -3.11 -m master_hermes profiles
```

## Secrets on Windows

- Keep `.env` in the clone. It is gitignored.
- Keep SSH private keys in `%USERPROFILE%\.ssh` with the permissions Windows OpenSSH expects. Do not copy them into the repository or into `secrets/`.
- Do not store the Oracle instance's vault secrets in the Windows clone.
- If a GUI editor saves `.env` as UTF-16, recreate it as UTF-8. The router reads the process environment, not the file, until you load it yourself.

## Line endings

`.gitattributes` marks text as LF, except PowerShell files. If `core.autocrlf` rewrites shell scripts, set it to `false` for this clone before committing:

```powershell
git config core.autocrlf false
```

That config is local to the clone. Do not force it on other repositories from here.
