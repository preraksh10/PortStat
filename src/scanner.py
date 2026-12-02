"""TCP socket, Docker container, and process metadata scanner."""

from __future__ import annotations

import logging
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import psutil

from src.config import (
    DEFAULT_DEV_PORTS,
    DOCKER_PROXY_EXES,
    ConfigManager,
    PortProcessInfo,
)

log = logging.getLogger(__name__)

# Seconds a ``docker ps`` port map is reused before querying Docker again.
DOCKER_MAP_TTL_SEC: float = 12.0

# Host side of a Docker port mapping, e.g. ``0.0.0.0:5432->5432/tcp``,
# ``[::]:8080->80/tcp`` or a range ``0.0.0.0:8000-8002->8000-8002/tcp``.
_DOCKER_PORT_RE = re.compile(r":(\d+)(?:-(\d+))?->")


def parse_docker_ports(ps_output: str) -> dict[int, str]:
    """Parse ``docker ps --format '{{.Names}}\\t{{.Ports}}'`` output.

    Args:
        ps_output: Raw stdout from ``docker ps``.

    Returns:
        dict[int, str]: Mapping of published host port to container name.
    """
    port_map: dict[int, str] = {}
    for line in ps_output.strip().splitlines():
        parts = line.split("\t", 1)
        if len(parts) != 2:
            continue
        container_name, ports_str = parts
        for match in _DOCKER_PORT_RE.finditer(ports_str):
            start = int(match.group(1))
            end = int(match.group(2)) if match.group(2) else start
            for host_port in range(start, min(end, start + 1024) + 1):
                port_map[host_port] = container_name
    return port_map


def filter_entries(
    entries: list[PortProcessInfo], search_query: str
) -> list[PortProcessInfo]:
    """Filter scanned entries in memory by a case-insensitive search query.

    Matches against port, process name, command summary, working directory,
    and Docker container name.
    """
    query = search_query.strip().lower()
    if not query:
        return list(entries)
    return [
        entry
        for entry in entries
        if query
        in (
            f"{entry.port} {entry.name} {entry.command_summary} "
            f"{entry.cwd} {entry.docker_container}"
        ).lower()
    ]


def is_port_listening(port: int) -> bool:
    """Return ``True`` if any process is listening on local TCP ``port``."""
    try:
        return any(
            conn.status == psutil.CONN_LISTEN and conn.laddr and conn.laddr.port == port
            for conn in psutil.net_connections(kind="inet")
        )
    except (psutil.AccessDenied, OSError):
        return False


class PortScanner:
    """Scans local TCP listening ports and enriches them with process/Docker metadata."""

    def __init__(self, config_manager: ConfigManager) -> None:
        """Initialize the scanner with a shared configuration manager.

        Args:
            config_manager: Active ``ConfigManager`` instance.
        """
        self._config_manager = config_manager
        self._docker_lock = threading.Lock()
        self._docker_map: dict[int, str] = {}
        self._docker_map_time: float = 0.0

    @staticmethod
    def _format_uptime(create_time: float) -> str:
        """Format elapsed time since process creation into a compact badge."""
        elapsed = max(0, int(time.time() - create_time))
        if elapsed < 60:
            return "<1m"
        if elapsed < 3600:
            return f"{elapsed // 60}m"
        if elapsed < 86400:
            return f"{elapsed // 3600}h"
        return f"{elapsed // 86400}d"

    @staticmethod
    def _query_docker_port_map() -> dict[int, str]:
        """Query running Docker containers to map host ports to container names."""
        creation_flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        try:
            proc = subprocess.run(
                ["docker", "ps", "--format", "{{.Names}}\t{{.Ports}}"],
                capture_output=True,
                text=True,
                timeout=1.2,
                creationflags=creation_flags,
                check=False,
            )
            if proc.returncode != 0 or not proc.stdout.strip():
                return {}
        except (OSError, subprocess.SubprocessError) as exc:
            # Expected when Docker is not installed or not running.
            log.debug("docker ps unavailable: %s", exc)
            return {}
        return parse_docker_ports(proc.stdout)

    def _get_docker_port_map(self) -> dict[int, str]:
        """Return the Docker port map, reusing a cached copy for a short TTL.

        Both the UI thread and the tray poller scan, so access is serialized.
        """
        with self._docker_lock:
            now = time.monotonic()
            if now - self._docker_map_time > DOCKER_MAP_TTL_SEC:
                self._docker_map = self._query_docker_port_map()
                self._docker_map_time = now
            return self._docker_map

    def invalidate_docker_cache(self) -> None:
        """Force the next scan to re-query Docker (e.g., after stopping a container)."""
        with self._docker_lock:
            self._docker_map_time = 0.0

    @staticmethod
    def _summarize_cmdline(exe_name: str, cmdline: list[str]) -> str:
        """Build a concise, readable summary from a process command-line array."""
        if not cmdline:
            return exe_name

        args = cmdline[1:] if len(cmdline) > 1 else cmdline
        cleaned: list[str] = []
        for token in args:
            if ("\\" in token or "/" in token) and not token.startswith("-"):
                parts = Path(token).parts
                cleaned.append("/".join(parts[-2:]) if len(parts) >= 2 else token)
            else:
                cleaned.append(token)

        summary = " ".join(cleaned).strip()
        if not summary:
            return exe_name
        return summary[:68] + "..." if len(summary) > 71 else summary

    @staticmethod
    def find_free_port(preferred_start: int = 3000) -> int:
        """Find an available local TCP port near ``preferred_start`` instantaneously.

        Uses ``psutil`` to skip occupied ports in memory and verifies with a
        non-blocking ``bind()`` call rather than slow ``connect_ex()`` probes.

        Args:
            preferred_start: Starting port number to check first.

        Returns:
            int: An unbound TCP port number ready for local use.
        """
        try:
            used_ports = {
                conn.laddr.port
                for conn in psutil.net_connections(kind="inet")
                if conn.laddr
            }
        except (psutil.AccessDenied, OSError):
            used_ports = set()

        for candidate in range(preferred_start, preferred_start + 500):
            if candidate in used_ports:
                continue
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                try:
                    sock.bind(("127.0.0.1", candidate))
                    return candidate
                except OSError:
                    continue

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            return int(sock.getsockname()[1])

    def scan(
        self,
        search_query: str = "",
        dev_only_override: bool | None = None,
    ) -> list[PortProcessInfo]:
        """Scan all active IPv4/IPv6 TCP listening sockets on the host.

        Args:
            search_query: Optional case-insensitive filter matched against port,
                process name, command summary, container name, or working directory.
            dev_only_override: Optional override for ``config.dev_ports_only``.

        Returns:
            list[PortProcessInfo]: Sorted list of listening port entries.
        """
        cfg = self._config_manager.config
        pinned_set = set(cfg.pinned_ports)
        dev_port_set = set(DEFAULT_DEV_PORTS) | pinned_set
        ignored_exes = set(cfg.ignored_executables)
        dev_only = (
            cfg.dev_ports_only if dev_only_override is None else dev_only_override
        )

        try:
            connections = psutil.net_connections(kind="inet")
        except (psutil.AccessDenied, OSError) as exc:
            log.warning("scan: could not list TCP connections: %s", exc)
            return []

        seen_port_pid: set[tuple[int, int]] = set()
        results: list[PortProcessInfo] = []

        for conn in connections:
            if conn.status != psutil.CONN_LISTEN or not conn.laddr:
                continue

            pid = conn.pid
            if pid is None or pid in (0, 4):
                continue

            port = conn.laddr.port
            if (port, pid) in seen_port_pid:
                continue
            seen_port_pid.add((port, pid))

            is_pinned = port in pinned_set
            is_dev = port in dev_port_set

            if dev_only and not is_dev:
                continue

            try:
                proc = psutil.Process(pid)
                with proc.oneshot():
                    name = proc.name()
                    if cfg.hide_system_noise and name.lower() in ignored_exes:
                        if not is_dev:
                            continue

                    try:
                        cmdline = proc.cmdline()
                    except (psutil.AccessDenied, psutil.ZombieProcess):
                        cmdline = []

                    try:
                        cwd = proc.cwd()
                    except (psutil.AccessDenied, psutil.ZombieProcess, OSError):
                        cwd = ""

                    try:
                        mem_mb = round(proc.memory_info().rss / (1024 * 1024), 1)
                    except (psutil.AccessDenied, psutil.ZombieProcess):
                        mem_mb = 0.0

                    try:
                        uptime_str = self._format_uptime(proc.create_time())
                    except (psutil.AccessDenied, psutil.ZombieProcess):
                        uptime_str = "?"

            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue

            container_name = ""
            if name.lower() in DOCKER_PROXY_EXES:
                container_name = self._get_docker_port_map().get(port, "")

            cmd_summary = self._summarize_cmdline(name, cmdline)
            if container_name:
                cmd_summary = f"Docker Container: {container_name} ({cmd_summary})"

            results.append(
                PortProcessInfo(
                    port=port,
                    pid=pid,
                    name=name,
                    command_summary=cmd_summary,
                    raw_cmdline=cmdline,
                    cwd=cwd,
                    memory_mb=mem_mb,
                    uptime_str=uptime_str,
                    is_dev_port=is_dev,
                    is_pinned=is_pinned,
                    docker_container=container_name,
                )
            )

        results.sort(
            key=lambda item: (
                not item.is_pinned,
                not item.is_dev_port,
                item.port,
            )
        )
        return filter_entries(results, search_query)

    def count_active_dev_ports(self) -> int:
        """Count distinct active developer or pinned ports for the tray badge."""
        entries = self.scan(search_query="", dev_only_override=True)
        return len({entry.port for entry in entries})
