"""Run ``ccswap menubar`` as a systemd user service on Linux.

Mirrors ``ccswap.launch_agent`` (macOS) and ``ccswap.windows_service`` (Windows):
a per-user systemd unit starts the status bar with the graphical session,
restarts it on crash (``Restart=on-failure``), and respects a deliberate Quit
(exit 0) as well as already-running (exit 3) and incomplete-drain quit (exit 4).

The unit pins the installed console script rather than ``sys.executable`` so
upgrades keep the same ExecStart path, and forwards only allowlisted proxy/TLS
environment variables (owner-only unit file, atomic write).
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

from ccswap.exceptions import ClaudeSwitchError
from ccswap.fsutil import atomic_write_bytes
from ccswap.launch_agent import RESTART_MARKER

LABEL = "ccswap-menubar.service"
EXIT_ALREADY_RUNNING = 3
EXIT_QUIT_INCOMPLETE = 4

_EXTRA_PATH_DIRS = ("~/.local/bin", "/usr/local/bin")
_BASE_PATH_DIRS = ("/usr/bin", "/bin", "/usr/sbin", "/sbin")

_FORWARDED_ENV_KEYS = (
    "https_proxy", "HTTPS_PROXY", "http_proxy", "HTTP_PROXY",
    "no_proxy", "NO_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR",
)


def _require_linux() -> None:
    if sys.platform != "linux":
        raise ClaudeSwitchError("The systemd user service is only available on Linux.")


def unit_path(label: str = LABEL, home: Path | None = None) -> Path:
    """Absolute path of the systemd user unit file for ``label``."""
    if home is not None:
        config_root = home / ".config"
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME")
        config_root = Path(xdg) if xdg else Path.home() / ".config"
    return config_root / "systemd" / "user" / label


def resolve_program() -> list[str]:
    """Argv prefix that systemd should run, minus the ``menubar`` subcommand.

    Prefers the installed console script (stable across tool upgrades; not
    symlink-resolved) and falls back to ``sys.executable -m ccswap``.
    """
    candidate = sys.argv[0] if sys.argv and sys.argv[0] else None
    if candidate is not None:
        absolute = Path(os.path.abspath(candidate))
        if absolute.name == "ccswap" and absolute.is_file():
            return [str(absolute)]

    which = shutil.which("ccswap")
    if which:
        return [str(Path(os.path.abspath(which)))]

    return [sys.executable, "-m", "ccswap"]


def _path_env(program: list[str]) -> str:
    """PATH for the service, with the program's own directory first."""
    dirs: list[str] = []
    first = Path(program[0]).parent
    if str(first) not in ("", "."):
        dirs.append(str(first))
    for extra in (*_EXTRA_PATH_DIRS, *_BASE_PATH_DIRS):
        expanded = os.path.expanduser(extra)
        if expanded not in dirs:
            dirs.append(expanded)
    return ":".join(dirs)


def _forwarded_env(env: Mapping[str, str]) -> dict[str, str]:
    """Allowlisted variables from ``env`` for the user unit."""
    return {k: env[k] for k in _FORWARDED_ENV_KEYS if k in env}


def _systemd_quote(value: str) -> str:
    """Quote a value for systemd ExecStart= or Environment= lines."""
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("%", "%%")
        .replace("$", "$$")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
    )
    return f'"{escaped}"'


def build_unit(
    program: list[str] | None = None,
    label: str = LABEL,
    env: Mapping[str, str] | None = None,
) -> str:
    """Render the systemd user unit file text."""
    program = program or resolve_program()
    env = os.environ if env is None else env
    argv = [*program, "menubar"]
    exec_start = " ".join(_systemd_quote(part) for part in argv)
    env_vars = {"PATH": _path_env(program), **_forwarded_env(env)}
    env_lines = [
        f"Environment={_systemd_quote(f'{k}={v}')}"
        for k, v in env_vars.items()
    ]
    lines = [
        "[Unit]",
        "Description=ccswap status bar",
        "PartOf=graphical-session.target",
        "After=graphical-session.target",
        "",
        "[Service]",
        "Type=simple",
        f"ExecStart={exec_start}",
        "Restart=on-failure",
        "RestartSec=5",
        f"SuccessExitStatus=0 {EXIT_ALREADY_RUNNING} {EXIT_QUIT_INCOMPLETE}",
        *env_lines,
        "",
        "[Install]",
        "WantedBy=graphical-session.target",
        "",
    ]
    return "\n".join(lines)


def _systemctl(*args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["systemctl", "--user", *args],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as exc:
        raise ClaudeSwitchError(
            "systemctl not found; systemd --user is required for login startup on Linux."
        ) from exc


def _parse_show(stdout: str) -> dict[str, str]:
    props: dict[str, str] = {}
    for line in stdout.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            props[key.strip()] = value.strip()
    return props


def status(label: str = LABEL, home: Path | None = None) -> dict:
    """Installed / active / running state, plus MainPID when running."""
    _require_linux()
    target = unit_path(label, home)
    shown = _systemctl(
        "show", label,
        "--property=LoadState,ActiveState,SubState,MainPID,UnitFileState",
    )
    props = _parse_show(shown.stdout) if shown.returncode == 0 else {}
    active_state = props.get("ActiveState", "")
    sub_state = props.get("SubState", "")
    unit_file_state = props.get("UnitFileState", "")
    raw_pid = props.get("MainPID", "0")
    pid = int(raw_pid) if raw_pid.isdigit() and int(raw_pid) > 0 else None
    loaded = active_state in ("active", "activating", "reloading")
    if active_state == "active" and sub_state == "running":
        state = "running"
    elif active_state in ("activating", "reloading", "deactivating", "failed"):
        state = active_state
    else:
        state = "stopped"
    return {
        "label": label,
        "installed": target.exists(),
        "enabled": unit_file_state == "enabled",
        "loaded": loaded,
        "state": state,
        "pid": pid,
        "unit": str(target),
    }


def install(
    label: str = LABEL,
    home: Path | None = None,
    program: list[str] | None = None,
    env: Mapping[str, str] | None = None,
) -> dict:
    """Write the systemd user unit, enable it for graphical login, and start it."""
    _require_linux()
    program = program or resolve_program()
    target = unit_path(label, home)
    target.parent.mkdir(parents=True, exist_ok=True)
    # Atomic + owner-only (0600): forwarded proxy env vars may carry credentials.
    atomic_write_bytes(target, build_unit(program, label, env).encode("utf-8"))

    reloaded = _systemctl("daemon-reload")
    if reloaded.returncode != 0:
        detail = (reloaded.stderr or reloaded.stdout or "").strip()
        raise ClaudeSwitchError(
            f"systemctl --user daemon-reload failed (exit {reloaded.returncode})"
            + (f": {detail}" if detail else "")
        )

    enabled = _systemctl("enable", label)
    if enabled.returncode != 0:
        detail = (enabled.stderr or enabled.stdout or "").strip()
        raise ClaudeSwitchError(
            f"systemctl --user enable failed (exit {enabled.returncode})"
            + (f": {detail}" if detail else "")
        )

    started = _systemctl("restart", label)
    if started.returncode != 0:
        detail = (started.stderr or started.stdout or "").strip()
        raise ClaudeSwitchError(
            f"systemctl --user restart failed (exit {started.returncode})"
            + (f": {detail}" if detail else "")
        )

    info = status(label, home)
    return {
        **info,
        "program": [*program, "menubar"],
    }


def uninstall(label: str = LABEL, home: Path | None = None) -> dict:
    """Stop, disable, and remove the systemd user unit."""
    _require_linux()
    target = unit_path(label, home)
    before = status(label, home)
    if before["loaded"] or before["enabled"] or before["installed"]:
        disabled = _systemctl("disable", "--now", label)
        if disabled.returncode != 0 and status(label, home)["loaded"]:
            detail = (disabled.stderr or disabled.stdout or "").strip()
            raise ClaudeSwitchError(
                f"systemctl --user disable --now failed (exit {disabled.returncode})"
                + (f": {detail}" if detail else "")
            )

    existed = target.exists()
    if existed:
        target.unlink()

    _systemctl("daemon-reload")
    _systemctl("reset-failed", label)

    return {
        "label": label,
        "was_loaded": before["loaded"],
        "removed_unit": existed,
        "unit": str(target),
    }


def _ask_menubar_restart(pid: int, backup_dir: Path | None) -> bool:
    if backup_dir is None:
        from ccswap.paths import get_backup_root

        backup_dir = get_backup_root()
    try:
        if int((backup_dir / RESTART_MARKER).read_text(encoding="utf-8")) != pid:
            return False
        os.kill(pid, signal.SIGUSR1)
    except (OSError, ValueError):
        return False
    return True


def restart_running(
    backup_dir: Path | None = None, label: str = LABEL, home: Path | None = None
) -> dict[str, bool]:
    """Ask a running Linux menubar service to restart cleanly via SIGUSR1."""
    _require_linux()
    if not unit_path(label, home).exists():
        return {}
    pid = status(label, home)["pid"]
    if pid is None:
        return {}
    return {label: _ask_menubar_restart(pid, backup_dir)}
