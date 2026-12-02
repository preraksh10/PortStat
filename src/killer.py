"""Safe process tree termination, restart, Docker stop, and Windows startup helpers."""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

import psutil

from src.config import (
    DOCKER_PROXY_EXES,
    PortProcessInfo,
    get_app_base_dir,
    get_app_executable,
    is_frozen,
)

log = logging.getLogger(__name__)

# Processes whose termination crashes or destabilizes Windows. Never killed,
# even when PortStat runs elevated.
PROTECTED_EXECUTABLES: Final[frozenset[str]] = frozenset(
    {
        "system",
        "registry",
        "smss.exe",
        "csrss.exe",
        "wininit.exe",
        "winlogon.exe",
        "services.exe",
        "lsass.exe",
        "lsaiso.exe",
        "svchost.exe",
        "fontdrvhost.exe",
        "dwm.exe",
        "memcompression",
        "secure system",
    }
)

# Shells sit between supervisors and servers (e.g. nodemon -> cmd.exe -> node).
SHELL_EXES: Final[frozenset[str]] = frozenset(
    {"cmd.exe", "powershell.exe", "pwsh.exe", "bash.exe", "sh.exe"}
)

# Never walk up into these: killing them would close the user's terminal or IDE.
NEVER_ASCEND_EXES: Final[frozenset[str]] = frozenset(
    {
        "explorer.exe",
        "code.exe",
        "windowsterminal.exe",
        "openconsole.exe",
        "conhost.exe",
        "devenv.exe",
        "idea64.exe",
        "pycharm64.exe",
        "webstorm64.exe",
    }
)

# Command-line markers of file-watching supervisors that respawn servers.
SUPERVISOR_TOKENS: Final[tuple[str, ...]] = (
    "nodemon",
    "ts-node-dev",
    "node-dev",
    "--reload",
    "--watch",
    "watchfiles",
    "watchmedo",
    "tsx watch",
)

MAX_ASCEND_DEPTH: Final[int] = 4

# Database ports: no browser "Open" action and skipped by "Stop All Dev Servers".
DB_ONLY_PORTS: Final[frozenset[int]] = frozenset({3306, 5432, 6379, 27017})


@dataclass(frozen=True)
class KillResult:
    """Outcome of a process tree termination or restart attempt.

    Attributes:
        success: ``True`` if the operation completed cleanly.
        message: Human-readable status or error message for UI feedback.
        process: Newly launched process for restarts (used to verify startup).
    """

    success: bool
    message: str
    process: subprocess.Popen[bytes] | None = field(default=None, compare=False)


def _safe_name(proc: psutil.Process) -> str:
    try:
        return proc.name().lower()
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
        return ""


def _safe_cmdline(proc: psutil.Process) -> list[str]:
    try:
        return proc.cmdline()
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
        return []


def _own_lineage_pids() -> set[int]:
    """PIDs of PortStat itself and every ancestor (killing those kills PortStat)."""
    pids = {os.getpid()}
    try:
        pids.update(p.pid for p in psutil.Process().parents())
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        pass
    return pids


def protection_reason(proc: psutil.Process) -> str | None:
    """Return why ``proc`` must not be killed, or ``None`` if it is safe."""
    if proc.pid in (0, 4):
        return "Refusing to terminate system PID."
    name = _safe_name(proc)
    if name in PROTECTED_EXECUTABLES:
        return f"Refusing to terminate critical Windows process {name} (PID {proc.pid})."
    if proc.pid in _own_lineage_pids():
        return f"Refusing to terminate PortStat or its parent process (PID {proc.pid})."
    return None


def _is_supervisor_of(parent: psutil.Process, child: psutil.Process) -> bool:
    """Heuristically decide whether ``parent`` relaunches ``child`` when it dies."""
    parent_cmd = _safe_cmdline(parent)
    child_cmd = _safe_cmdline(child)
    if not parent_cmd:
        return False

    # Venv redirector, Django/Flask/Werkzeug reloaders re-exec with identical args.
    if child_cmd and len(parent_cmd) > 1 and parent_cmd[1:] == child_cmd[1:]:
        return True

    # pip console-script launchers (uvicorn.exe, flask.exe) pass their own path.
    try:
        parent_exe = os.path.normcase(parent.exe())
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
        parent_exe = ""
    if parent_exe and any(os.path.normcase(tok) == parent_exe for tok in child_cmd[1:]):
        return True

    joined = " ".join(parent_cmd).lower()
    return any(token in joined for token in SUPERVISOR_TOKENS)


def find_server_root(pid: int) -> psutil.Process:
    """Walk up from the listening process to the supervisor that owns it.

    Killing only the process holding the port lets reloaders such as
    ``uvicorn --reload`` or ``nodemon`` immediately respawn it, so we stop at
    the top-most supervisor instead. Shells, terminals, IDEs, protected system
    processes and PortStat's own ancestry are never included.
    """
    current = psutil.Process(pid)
    lineage = _own_lineage_pids()

    for _ in range(MAX_ASCEND_DEPTH):
        try:
            parent = current.parent()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            break
        if parent is None:
            break

        candidate = parent
        # Look through one intermediate shell (nodemon on Windows spawns via cmd.exe).
        if _safe_name(parent) in SHELL_EXES:
            try:
                grandparent = parent.parent()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                break
            if grandparent is None:
                break
            joined = " ".join(_safe_cmdline(grandparent)).lower()
            if not any(token in joined for token in SUPERVISOR_TOKENS):
                break
            candidate = grandparent
        elif not _is_supervisor_of(parent, current):
            break

        cand_name = _safe_name(candidate)
        if (
            cand_name in NEVER_ASCEND_EXES
            or cand_name in SHELL_EXES
            or cand_name in PROTECTED_EXECUTABLES
            or candidate.pid in lineage
        ):
            break
        current = candidate

    return current


def kill_process_tree(pid: int, timeout_sec: float = 0.8) -> KillResult:
    """Terminate a process and all recursive child processes.

    Children are signaled before the parent. On Windows ``terminate()`` maps to
    ``TerminateProcess`` (an immediate hard stop), so the wait only confirms the
    processes have actually exited; survivors are then force-killed.

    Args:
        pid: Process identifier of the tree root.
        timeout_sec: Seconds to wait for exit before force-killing survivors.

    Returns:
        KillResult: Structured result indicating whether the process exited.
    """
    if pid in (0, 4):
        return KillResult(success=False, message="Refusing to terminate system PID.")

    try:
        parent = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return KillResult(success=True, message=f"PID {pid} already exited.")
    except psutil.AccessDenied:
        return KillResult(
            success=False,
            message=f"Access denied for PID {pid}. Try running as Administrator.",
        )

    reason = protection_reason(parent)
    if reason:
        return KillResult(success=False, message=reason)

    try:
        children = parent.children(recursive=True)
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        children = []

    lineage = _own_lineage_pids()
    children = [
        child
        for child in children
        if child.pid not in lineage and _safe_name(child) not in PROTECTED_EXECUTABLES
    ]
    targets = [*children, parent]

    for proc in targets:
        try:
            proc.terminate()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    _, alive = psutil.wait_procs(targets, timeout=timeout_sec)

    for proc in alive:
        try:
            proc.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    if alive:
        _, still_alive = psutil.wait_procs(alive, timeout=0.4)
        if still_alive:
            return KillResult(
                success=False,
                message=f"PID {pid} resisted termination (elevated privileges required).",
            )

    return KillResult(success=True, message=f"Stopped process tree (PID {pid}).")


def stop_docker_container(container_name: str, timeout_sec: int = 5) -> KillResult:
    """Stop a single Docker container instead of killing Docker Desktop."""
    creation_flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        proc = subprocess.run(
            ["docker", "stop", "-t", str(timeout_sec), container_name],
            capture_output=True,
            text=True,
            timeout=timeout_sec + 25,
            creationflags=creation_flags,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return KillResult(success=False, message=f"docker stop failed: {exc}")
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip().splitlines()
        return KillResult(
            success=False,
            message=f"docker stop {container_name} failed: {detail[-1] if detail else proc.returncode}",
        )
    return KillResult(success=True, message=f"Stopped Docker container {container_name}.")


def stop_server(pid: int) -> KillResult:
    """Stop the server listening as ``pid`` including any respawning supervisor."""
    try:
        root = find_server_root(pid)
    except psutil.NoSuchProcess:
        return KillResult(success=True, message=f"PID {pid} already exited.")
    except psutil.AccessDenied:
        return kill_process_tree(pid)

    result = kill_process_tree(root.pid)
    if result.success and root.pid != pid:
        return KillResult(
            success=True,
            message=f"Stopped server PID {pid} and its supervisor {_safe_name(root) or 'process'} (PID {root.pid}).",
        )
    return result


def stop_entry(entry: PortProcessInfo) -> KillResult:
    """Stop whatever is serving ``entry``: a Docker container or a process tree."""
    if entry.docker_container:
        result = stop_docker_container(entry.docker_container)
    elif entry.name.lower() in DOCKER_PROXY_EXES:
        result = KillResult(
            success=False,
            message=(
                f"Port :{entry.port} is forwarded by {entry.name}. Stop the container "
                "or WSL service instead of killing the Docker/WSL backend."
            ),
        )
    else:
        result = stop_server(entry.pid)
    log.log(
        logging.INFO if result.success else logging.WARNING,
        "stop :%s (%s, PID %s): %s",
        entry.port,
        entry.docker_container or entry.name,
        entry.pid,
        result.message,
    )
    return result


def entry_key(entry: PortProcessInfo) -> str:
    """Identity of what stopping ``entry`` acts on (a container or a PID).

    One server often listens on several ports, or on IPv4 and IPv6, so callers
    stopping many entries use this to act on each target once.
    """
    return f"docker:{entry.docker_container}" if entry.docker_container else f"pid:{entry.pid}"


def dev_server_targets(entries: list[PortProcessInfo]) -> list[PortProcessInfo]:
    """Entries "Stop All Dev Servers" acts on: dev/pinned ports, minus databases.

    Returns one entry per ``entry_key`` so each server or container is stopped once.
    """
    targets: list[PortProcessInfo] = []
    seen: set[str] = set()
    for entry in entries:
        if not entry.is_dev_port or entry.port in DB_ONLY_PORTS:
            continue
        key = entry_key(entry)
        if key in seen:
            continue
        seen.add(key)
        targets.append(entry)
    return targets


def _resolve_executable(cmdline: list[str], env: dict[str, str] | None) -> list[str]:
    """Resolve a bare executable name using the original process's PATH."""
    exe = cmdline[0]
    if os.path.isabs(exe) or not env:
        return cmdline
    resolved = shutil.which(exe, path=env.get("PATH") or env.get("Path"))
    return [resolved, *cmdline[1:]] if resolved else cmdline


def restart_server(
    pid: int,
    fallback_cmdline: list[str],
    fallback_cwd: str,
) -> KillResult:
    """Stop a server (and its supervisor) and relaunch it as it was originally run.

    The command line, working directory and environment are captured from the
    top-most supervisor before termination, so reloaders, ``.env``-derived
    variables and virtual environments (``__PYVENV_LAUNCHER__``) keep working.
    The relaunched server gets its own console window so its output is visible.

    Args:
        pid: Process identifier currently listening on the port.
        fallback_cmdline: Command line to use if the live one is unreadable.
        fallback_cwd: Working directory to use if the live one is unreadable.

    Returns:
        KillResult: Outcome; ``process`` holds the new ``Popen`` on success.
    """
    try:
        root = find_server_root(pid)
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        root = None

    cmdline: list[str] = fallback_cmdline
    cwd = fallback_cwd
    env: dict[str, str] | None = None
    if root is not None:
        cmdline = _safe_cmdline(root) or fallback_cmdline
        try:
            cwd = root.cwd() or fallback_cwd
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
            pass
        try:
            env = dict(root.environ()) or None
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
            env = None

    if not cmdline:
        return KillResult(
            success=False,
            message="Cannot restart: process command line unavailable.",
        )

    stop_result = kill_process_tree(root.pid if root is not None else pid)
    if not stop_result.success:
        return stop_result

    work_dir = cwd if (cwd and os.path.isdir(cwd)) else None
    popen_kwargs: dict[str, object] = {}
    if sys.platform == "win32":
        popen_kwargs["creationflags"] = (
            subprocess.CREATE_NEW_CONSOLE | subprocess.CREATE_NEW_PROCESS_GROUP
        )
    else:
        popen_kwargs["start_new_session"] = True

    try:
        new_proc = subprocess.Popen(
            _resolve_executable(cmdline, env),
            cwd=work_dir,
            env=env,
            stdin=subprocess.DEVNULL,
            **popen_kwargs,  # type: ignore[arg-type]
        )
    except OSError as exc:
        log.error("restart: relaunch of %s failed: %s", cmdline, exc)
        return KillResult(
            success=False,
            message=f"Stopped old PID {pid}, but restart failed: {exc}",
        )
    log.info("restart: relaunched %s as PID %s (cwd %s)", cmdline, new_proc.pid, work_dir)
    return KillResult(
        success=True,
        message=f"Relaunched (new PID {new_proc.pid}), waiting for port...",
        process=new_proc,
    )


def _get_startup_shortcut_path() -> Path:
    """Return path to the Windows Startup folder .lnk shortcut."""
    appdata = os.environ.get("APPDATA", "")
    startup_dir = (
        Path(appdata)
        / "Microsoft"
        / "Windows"
        / "Start Menu"
        / "Programs"
        / "Startup"
    )
    return startup_dir / "PortStat.lnk"


def is_startup_enabled() -> bool:
    """Check whether PortStat is configured to launch on Windows login."""
    if sys.platform != "win32":
        return False
    return _get_startup_shortcut_path().exists()


def _startup_launch_spec() -> tuple[str, str, str]:
    """Return ``(target, arguments, working_dir)`` for the login shortcut."""
    if is_frozen():
        exe = get_app_executable()
        return str(exe), "", str(exe.parent)
    # Prefer pythonw.exe so login autostart does not open a console window.
    exe = Path(sys.executable).resolve()
    pythonw = exe.with_name("pythonw.exe")
    return (
        str(pythonw if pythonw.exists() else exe),
        "-m src.main",
        str(get_app_base_dir()),
    )


def ps_quote(value: str) -> str:
    """Quote ``value`` as a literal PowerShell string.

    Single-quoted strings never expand ``$variables`` or backtick escapes;
    the only special character is ``'`` itself, written as ``''``.
    """
    return "'" + value.replace("'", "''") + "'"


def build_shortcut_script(
    shortcut_path: Path | str, target: str, arguments: str, work_dir: str
) -> str:
    """PowerShell that creates (or overwrites) a ``.lnk`` shortcut via WScript.Shell."""
    return (
        "$ws = New-Object -ComObject WScript.Shell; "
        f"$s = $ws.CreateShortcut({ps_quote(str(shortcut_path))}); "
        f"$s.TargetPath = {ps_quote(target)}; "
        f"$s.Arguments = {ps_quote(arguments)}; "
        f"$s.WorkingDirectory = {ps_quote(work_dir)}; "
        "$s.Save()"
    )


def set_startup_enabled(enable: bool) -> bool:
    """Create or remove a portable Startup folder shortcut without registry edits.

    Args:
        enable: ``True`` to create the Startup shortcut, ``False`` to remove it.

    Returns:
        bool: Resulting startup registration state.
    """
    if sys.platform != "win32":
        return False

    shortcut_path = _get_startup_shortcut_path()
    if not enable:
        try:
            shortcut_path.unlink(missing_ok=True)
        except OSError as exc:
            log.error("startup: could not remove %s: %s", shortcut_path, exc)
        return shortcut_path.exists()

    target, arguments, work_dir = _startup_launch_spec()
    ps_script = build_shortcut_script(shortcut_path, target, arguments, work_dir)
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_script],
            creationflags=subprocess.CREATE_NO_WINDOW,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log.error("startup: could not run PowerShell: %s", exc)
        return False
    if proc.returncode != 0:
        log.error("startup: shortcut creation failed: %s", (proc.stderr or proc.stdout).strip())
    return shortcut_path.exists()
