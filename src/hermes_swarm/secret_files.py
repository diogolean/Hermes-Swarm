"""Create secret files at mode 0600 and tighten ones that are already too open.

``Path.write_bytes`` creates a file as ``0o666`` masked by the process umask, so a
umask of ``022`` leaves ``0644`` until a later ``chmod``. These helpers open the
file with ``O_CREAT`` and mode ``0o600`` instead. A warning names the path only.
"""

from __future__ import annotations

import logging
import os
import stat
from pathlib import Path

log = logging.getLogger(__name__)


def _perm(path: Path) -> int | None:
    try:
        return path.stat().st_mode
    except OSError:
        return None


def tighten_secret_file(path: Path) -> None:
    """Set an existing file to 0600 when group or other can read it."""
    mode = _perm(path)
    if mode is None or not stat.S_ISREG(mode):
        return
    if mode & 0o077 == 0:
        return
    os.chmod(path, 0o600)
    log.warning("secret file was readable by group or other; permissions set to 0600: %s", path)


def tighten_secrets_dir(path: Path) -> None:
    """Set a secrets directory to 0700 when group or other can enter it."""
    mode = _perm(path)
    if mode is None or not stat.S_ISDIR(mode):
        return
    if mode & 0o077 == 0:
        return
    os.chmod(path, 0o700)
    log.warning("secrets directory was accessible by group or other; permissions set to 0700: %s", path)


def ensure_secret_parent(path: Path) -> None:
    """Create missing parents. A directory named ``secrets`` is mode 0700."""
    parent = path.parent
    missing: list[Path] = []
    current = parent
    while not current.exists():
        missing.append(current)
        if current.parent == current:
            break
        current = current.parent
    for directory in reversed(missing):
        mode = 0o700 if directory.name == "secrets" else 0o755
        try:
            os.mkdir(directory, mode)
        except FileExistsError:
            pass
    if parent.name == "secrets":
        tighten_secrets_dir(parent)


def create_secret_exclusive(path: Path, data: bytes) -> bool:
    """Create ``path`` at mode 0600. Return False when it already exists."""
    ensure_secret_parent(path)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    return True


def write_secret_bytes(path: Path, data: bytes) -> None:
    """Replace ``path`` with bytes that are mode 0600 before the name is published."""
    ensure_secret_parent(path)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, data)
    except Exception:
        os.close(fd)
        temporary.unlink(missing_ok=True)
        raise
    os.close(fd)
    os.replace(temporary, path)
    tighten_secret_file(path)


def write_secret_text(path: Path, text: str) -> None:
    write_secret_bytes(path, text.encode("utf-8"))
