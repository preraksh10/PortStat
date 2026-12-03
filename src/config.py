"""Configuration management and core data structures for PortStat."""

from __future__ import annotations

import json
import logging
import logging.handlers
import math
import sys
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from types import TracebackType
from typing import Any, Final

log = logging.getLogger(__name__)

LOG_FILE_NAME: Final[str] = "portstat.log"
LOG_MAX_BYTES: Final[int] = 512 * 1024
LOG_BACKUP_COUNT: Final[int] = 2

DEFAULT_DEV_PORTS: Final[list[int]] = [
    3000,  # React / Next.js / Express
    3001,
    4200,  # Angular
    5000,  # Flask / Vite preview
    5173,  # Vite
    5432,  # PostgreSQL
    6379,  # Redis
    8000,  # Django / FastAPI / Uvicorn
    8080,  # Tomcat / Spring / Frappe / Proxy
    8888,  # Jupyter
    9000,  # PHP-FPM / Portainer / SonarQube
    27017,  # MongoDB
    3306,  # MySQL / MariaDB
]

# Executables that forward ports on behalf of Docker / WSL. Killing these takes
# down the whole Docker Desktop or WSL networking stack, not a single server.
# ``wslrelay.exe`` forwards localhost ports for every WSL2 distro (and Docker's
# WSL2 backend); ``com.docker.proxy.exe`` is the forwarder in older Docker Desktop.
DOCKER_PROXY_EXES: Final[frozenset[str]] = frozenset(
    {
        "com.docker.backend.exe",
        "com.docker.proxy.exe",
        "wslhost.exe",
        "wslrelay.exe",
        "vpnkit.exe",
        "docker-proxy",
    }
)

# Window size limits in logical (DPI-independent) pixels.
MIN_WINDOW_WIDTH: Final[int] = 560
MIN_WINDOW_HEIGHT: Final[int] = 400
DEFAULT_WINDOW_WIDTH: Final[int] = 660
DEFAULT_WINDOW_HEIGHT: Final[int] = 540

MAX_POLL_INTERVAL_SEC: Final[float] = 300.0
MIN_POLL_INTERVAL_SEC: Final[float] = 1.0
DEFAULT_POLL_INTERVAL_SEC: Final[float] = 3.0

DEFAULT_IGNORED_EXECUTABLES: Final[list[str]] = [
    "system",
    "svchost.exe",
    "lsass.exe",
    "services.exe",
    "wininit.exe",
    "spoolsv.exe",
    "dashost.exe",
    "searchhost.exe",
]


def _nuitka_compiled() -> object | None:
    """Return Nuitka's ``__compiled__`` marker, or ``None`` when running from source.

    Nuitka does not set ``sys.frozen``; it defines ``__compiled__`` in every
    compiled module instead.
    """
    return globals().get("__compiled__")


def is_frozen() -> bool:
    """Return ``True`` when running as a built executable (Nuitka, PyInstaller, ...)."""
    return bool(getattr(sys, "frozen", False)) or _nuitka_compiled() is not None


def get_app_executable() -> Path:
    """Return the path of the executable the user actually launched.

    In a Nuitka onefile build ``sys.executable`` points into a temporary unpack
    folder that is deleted on exit, so the real binary is rebuilt from
    ``__compiled__.containing_dir`` and the original ``argv[0]``.
    """
    compiled = _nuitka_compiled()
    if compiled is not None:
        containing_dir = getattr(compiled, "containing_dir", None)
        if containing_dir:
            argv0 = getattr(compiled, "original_argv0", None) or sys.executable
            name = Path(argv0).name
            if sys.platform == "win32" and not name.lower().endswith(".exe"):
                name += ".exe"
            # resolve() follows links such as winget's "portstat" command alias,
            # so config.json lands next to the real executable.
            return (Path(containing_dir) / name).resolve()
    return Path(sys.executable).resolve()


def get_app_base_dir() -> Path:
    """Return the directory containing the built executable, or the project root.

    Returns:
        Path: Directory path where portable files (such as ``config.json``) live.
    """
    if is_frozen():
        return get_app_executable().parent
    return Path(__file__).resolve().parent.parent


def setup_logging(log_dir: Path | None = None, level: int = logging.INFO) -> Path | None:
    """Send PortStat's logs to a small rotating file next to ``config.json``.

    Also records uncaught exceptions from the main thread and worker threads,
    which would otherwise vanish when running under ``pythonw.exe`` or as a
    console-less executable. Safe to call more than once.

    Args:
        log_dir: Directory for ``portstat.log``. Defaults to the app base dir.
        level: Minimum level written to the file.

    Returns:
        Path | None: The log file path, or ``None`` if it could not be opened.
    """
    log_path = (log_dir or get_app_base_dir()) / LOG_FILE_NAME
    package_logger = logging.getLogger("src")
    package_logger.setLevel(level)

    for handler in package_logger.handlers:
        if (
            isinstance(handler, logging.handlers.RotatingFileHandler)
            # Resolve both: baseFilename keeps 8.3 short names (C:\Users\RUNNER~1).
            and Path(handler.baseFilename).resolve() == log_path.resolve()
        ):
            return log_path

    try:
        handler = logging.handlers.RotatingFileHandler(
            log_path,
            maxBytes=LOG_MAX_BYTES,
            backupCount=LOG_BACKUP_COUNT,
            encoding="utf-8",
            delay=True,
        )
    except OSError:
        return None
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)-7s %(name)s [%(threadName)s] %(message)s")
    )
    package_logger.addHandler(handler)

    def log_uncaught(
        exc_type: type[BaseException],
        exc: BaseException,
        tb: TracebackType | None,
    ) -> None:
        if not issubclass(exc_type, KeyboardInterrupt):
            package_logger.critical("Uncaught exception", exc_info=(exc_type, exc, tb))
        sys.__excepthook__(exc_type, exc, tb)

    def log_thread_uncaught(args: threading.ExceptHookArgs) -> None:
        if args.exc_type is not SystemExit:
            thread_name = args.thread.name if args.thread else "?"
            package_logger.critical(
                "Uncaught exception in thread %s",
                thread_name,
                exc_info=(args.exc_type, args.exc_value, args.exc_traceback),  # type: ignore[arg-type]
            )

    sys.excepthook = log_uncaught
    threading.excepthook = log_thread_uncaught
    return log_path


def _as_bool(value: Any) -> bool:
    """Parse a JSON boolean, also accepting common string/number spellings.

    ``bool("false")`` is ``True``, so strings are interpreted explicitly.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"true", "1", "yes", "on"}:
            return True
        if text in {"false", "0", "no", "off"}:
            return False
    raise ValueError(f"expected true/false, got {value!r}")


def _as_number(value: Any, minimum: float, maximum: float) -> float:
    """Parse a finite number (or numeric string) and clamp it to a range."""
    if isinstance(value, bool):
        raise TypeError(f"expected a number, got {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"expected a finite number, got {value!r}")
    return min(maximum, max(minimum, number))


def _as_ports(value: Any) -> list[int]:
    """Parse a list of TCP ports, dropping invalid items instead of failing."""
    if not isinstance(value, list):
        raise TypeError(f"expected a list of ports, got {value!r}")
    ports: set[int] = set()
    for item in value:
        try:
            if isinstance(item, bool):
                raise TypeError
            port = int(item)
        except (TypeError, ValueError):
            log.warning("config: ignoring invalid pinned port %r", item)
            continue
        if 1 <= port <= 65535:
            ports.add(port)
        else:
            log.warning("config: ignoring out-of-range pinned port %r", item)
    return sorted(ports)


def _as_exe_names(value: Any) -> list[str]:
    """Parse a list of executable names, lowercased; non-strings are dropped."""
    if not isinstance(value, list):
        raise TypeError(f"expected a list of executable names, got {value!r}")
    return [item.strip().lower() for item in value if isinstance(item, str) and item.strip()]


@dataclass
class PortProcessInfo:
    """Represents a single active TCP listening socket and its owning process.

    Attributes:
        port: Local TCP port number in ``LISTEN`` state.
        pid: Operating system process identifier.
        name: Executable name (e.g., ``python.exe``, ``node.exe``).
        command_summary: Human-readable script or command argument summary.
        raw_cmdline: Full command-line token list used for in-place process restart.
        cwd: Current working directory of the process, if accessible.
        memory_mb: Resident Set Size (RSS) memory usage in megabytes.
        uptime_str: Human-readable process age (e.g., ``14m``, ``2h``).
        is_dev_port: Whether the port matches known or pinned developer ports.
        is_pinned: Whether the user explicitly pinned this port in config.
        docker_container: Resolved Docker container name if port is forwarded by Docker.
    """

    port: int
    pid: int
    name: str
    command_summary: str
    raw_cmdline: list[str]
    cwd: str
    memory_mb: float
    uptime_str: str
    is_dev_port: bool
    is_pinned: bool = False
    docker_container: str = ""


@dataclass
class AppConfig:
    """User-configurable settings persisted next to the executable.

    Attributes:
        pinned_ports: Ports always highlighted at the top of the list.
        ignored_executables: Lowercase executable names hidden when filtering system noise.
        hide_system_noise: Whether to hide Windows background services when viewing all ports.
        dev_ports_only: Whether to show only developer/pinned ports matching the tray badge.
        poll_interval_sec: Background interval (seconds) for updating the tray badge.
        window_width: Saved popup window width in logical (unscaled) pixels.
        window_height: Saved popup window height in logical (unscaled) pixels.
    """

    pinned_ports: list[int] = field(default_factory=list)
    ignored_executables: list[str] = field(
        default_factory=lambda: list(DEFAULT_IGNORED_EXECUTABLES)
    )
    hide_system_noise: bool = True
    dev_ports_only: bool = True
    poll_interval_sec: float = DEFAULT_POLL_INTERVAL_SEC
    window_width: int = DEFAULT_WINDOW_WIDTH
    window_height: int = DEFAULT_WINDOW_HEIGHT


class ConfigManager:
    """Handles loading, updating, and saving ``config.json`` in portable mode."""

    def __init__(self, config_path: Path | None = None) -> None:
        """Initialize the configuration manager.

        Args:
            config_path: Optional explicit path to ``config.json``. Defaults to
                ``<app_base_dir>/config.json``.
        """
        self.config_path: Path = config_path or (get_app_base_dir() / "config.json")
        self.config: AppConfig = self._load()

    def _load(self) -> AppConfig:
        """Load configuration from disk, falling back to safe defaults on error.

        A file that is not valid JSON (or not a JSON object) is preserved as
        ``config.corrupt.json`` so the user's settings are not silently lost when
        defaults are written back. A single bad setting only resets that setting.
        """
        if not self.config_path.exists() or self.config_path.stat().st_size == 0:
            cfg = AppConfig()
            self.save(cfg)
            return cfg

        try:
            raw_data = json.loads(self.config_path.read_text(encoding="utf-8"))
            if not isinstance(raw_data, dict):
                raise TypeError("config root must be a JSON object")
        except (OSError, TypeError, ValueError) as exc:
            log.warning("config: %s is unreadable (%s); using defaults", self.config_path, exc)
            self._backup_corrupt_file()
            return AppConfig()

        return self._parse(raw_data)

    @staticmethod
    def _parse(raw_data: dict[str, Any]) -> AppConfig:
        """Build an ``AppConfig`` field by field, defaulting only invalid fields."""
        defaults = AppConfig()

        def read(key: str, parse: Any) -> Any:
            if key not in raw_data:
                return getattr(defaults, key)
            try:
                return parse(raw_data[key])
            except (TypeError, ValueError, OverflowError) as exc:
                log.warning("config: invalid %s (%s); using default", key, exc)
                return getattr(defaults, key)

        return AppConfig(
            pinned_ports=read("pinned_ports", _as_ports),
            ignored_executables=read("ignored_executables", _as_exe_names),
            hide_system_noise=read("hide_system_noise", _as_bool),
            dev_ports_only=read("dev_ports_only", _as_bool),
            poll_interval_sec=read(
                "poll_interval_sec",
                lambda v: _as_number(v, MIN_POLL_INTERVAL_SEC, MAX_POLL_INTERVAL_SEC),
            ),
            window_width=read(
                "window_width",
                lambda v: int(_as_number(v, MIN_WINDOW_WIDTH, 10_000)),
            ),
            window_height=read(
                "window_height",
                lambda v: int(_as_number(v, MIN_WINDOW_HEIGHT, 10_000)),
            ),
        )

    def _backup_corrupt_file(self) -> None:
        """Keep a copy of an unreadable config before defaults overwrite it."""
        backup_path = self.config_path.with_name("config.corrupt.json")
        try:
            backup_path.write_bytes(self.config_path.read_bytes())
        except OSError as exc:
            log.warning("config: could not back up corrupt file: %s", exc)

    def save(self, config: AppConfig | None = None) -> None:
        """Persist configuration atomically to disk.

        Args:
            config: Optional updated ``AppConfig`` instance to write.
        """
        if config is not None:
            self.config = config

        tmp_path = self.config_path.with_suffix(".tmp")
        try:
            tmp_path.write_text(
                json.dumps(asdict(self.config), indent=2),
                encoding="utf-8",
            )
            tmp_path.replace(self.config_path)
        except OSError as exc:
            log.error("config: could not save %s: %s", self.config_path, exc)
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

    def toggle_pin(self, port: int) -> bool:
        """Toggle pin status for a given TCP port and persist immediately.

        Args:
            port: TCP port number to pin or unpin.

        Returns:
            bool: ``True`` if the port is now pinned, ``False`` if unpinned.
        """
        if port in self.config.pinned_ports:
            self.config.pinned_ports.remove(port)
            pinned = False
        else:
            self.config.pinned_ports.append(port)
            self.config.pinned_ports.sort()
            pinned = True
        self.save()
        return pinned