"""Windows system tray controller with live active-port badge rendering."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable

import pystray
from PIL import Image, ImageDraw, ImageFont

from src import __version__
from src.config import ConfigManager
from src.scanner import PortScanner

log = logging.getLogger(__name__)


class TrayController:
    """Manages the pystray icon, dynamic badge updates, and background poller."""

    def __init__(
        self,
        scanner: PortScanner,
        config_manager: ConfigManager,
        on_toggle_popup: Callable[[], None],
        on_exit: Callable[[], None],
    ) -> None:
        """Initialize the system tray controller.

        Args:
            scanner: ``PortScanner`` instance for periodic active-port counting.
            config_manager: ``ConfigManager`` holding poll interval settings.
            on_toggle_popup: Thread-safe callback to show/hide the popup UI.
            on_exit: Thread-safe callback to shut down the application cleanly.
        """
        self._scanner = scanner
        self._config_manager = config_manager
        self._on_toggle_popup = on_toggle_popup
        self._on_exit = on_exit
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._force_redraw = False
        self._last_count: int = -1

        initial_count = self._scanner.count_active_dev_ports()
        self._last_count = initial_count

        menu = pystray.Menu(
            pystray.MenuItem(
                "Open PortStat",
                lambda _icon, _item: self._on_toggle_popup(),
                default=True,
            ),
            pystray.MenuItem(
                "Refresh Badge",
                lambda _icon, _item: self.request_refresh(),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(f"PortStat v{__version__}", None, enabled=False),
            pystray.MenuItem("Quit", lambda _icon, _item: self._on_exit()),
        )

        self._icon = pystray.Icon(
            name="PortStat",
            icon=self._render_icon(initial_count),
            title=self._build_tooltip(initial_count),
            menu=menu,
        )

    @staticmethod
    def _build_tooltip(active_count: int) -> str:
        """Build hover tooltip text for the system tray icon."""
        if active_count == 0:
            return "PortStat — No active dev ports"
        noun = "port" if active_count == 1 else "ports"
        return f"PortStat — {active_count} active dev {noun}"

    @staticmethod
    def _render_icon(active_count: int) -> Image.Image:
        """Generate a 64x64 RGBA tray icon with an optional active-port badge.

        Args:
            active_count: Current number of active developer ports.

        Returns:
            Image.Image: Rendered Pillow RGBA image ready for ``pystray``.
        """
        size = 64
        img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)

        # Rounded dark slate background square
        draw.rounded_rectangle(
            [(4, 4), (60, 60)],
            radius=14,
            fill=(17, 24, 39, 255),
            outline=(59, 130, 246, 255),
            width=3,
        )

        # Stylized port plug / node glyph
        draw.ellipse([(18, 22), (34, 38)], fill=(96, 165, 250, 255))
        draw.rectangle([(10, 28), (18, 32)], fill=(96, 165, 250, 255))
        draw.rectangle([(34, 24), (44, 27)], fill=(147, 197, 253, 255))
        draw.rectangle([(34, 33), (44, 36)], fill=(147, 197, 253, 255))

        # Active port badge in bottom-right corner
        if active_count > 0:
            badge_text = "9+" if active_count > 9 else str(active_count)
            draw.ellipse(
                [(34, 34), (62, 62)],
                fill=(220, 38, 38, 255),
                outline=(17, 24, 39, 255),
                width=2,
            )
            font = ImageFont.load_default()
            bbox = draw.textbbox((0, 0), badge_text, font=font)
            text_w = bbox[2] - bbox[0]
            text_h = bbox[3] - bbox[1]
            draw.text(
                (48 - text_w // 2, 48 - text_h // 2 - 1),
                badge_text,
                fill=(255, 255, 255, 255),
                font=font,
            )

        return img

    def refresh_badge(self, force: bool = False) -> None:
        """Recount active developer ports and update the tray icon if changed.

        Args:
            force: If ``True``, redraw the icon even when the count is unchanged.
        """
        count = self._scanner.count_active_dev_ports()
        if force or count != self._last_count:
            self._last_count = count
            self._icon.icon = self._render_icon(count)
            self._icon.title = self._build_tooltip(count)

    def request_refresh(self) -> None:
        """Ask the poller thread to recount immediately (safe from any thread).

        Scanning happens on the poller thread so callers such as the Tk UI never
        block on ``psutil`` or ``docker ps``.
        """
        self._force_redraw = True
        self._wake_event.set()

    def _poll_loop(self) -> None:
        """Background loop periodically refreshing the tray badge."""
        while not self._stop_event.is_set():
            interval = self._config_manager.config.poll_interval_sec
            self._wake_event.wait(timeout=interval)
            self._wake_event.clear()
            if self._stop_event.is_set():
                break
            force, self._force_redraw = self._force_redraw, False
            try:
                self.refresh_badge(force=force)
            except Exception:
                # Never let a transient OS error end the poller; record it instead.
                log.exception("tray: badge refresh failed")
                continue

    def start(self) -> None:
        """Start the tray icon and background polling thread."""
        poller = threading.Thread(
            target=self._poll_loop,
            name="PortBadgePoller",
            daemon=True,
        )
        poller.start()
        self._icon.run_detached()

    def stop(self) -> None:
        """Stop background polling and remove the system tray icon."""
        self._stop_event.set()
        self._wake_event.set()
        try:
            self._icon.stop()
        except Exception:
            log.debug("tray: icon.stop() failed", exc_info=True)
        time.sleep(0.05)