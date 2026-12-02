"""Generates assets/icon.ico for Windows executable branding."""

import sys
from pathlib import Path

# Allow running as ``python scripts/generate_ico.py`` from any directory.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.tray import TrayController  # noqa: E402


def generate_ico() -> None:
    """Render base icon at 64x64 and export multi-size Windows .ico."""
    assets_dir = Path(__file__).resolve().parent.parent / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    ico_path = assets_dir / "icon.ico"

    base_img = TrayController._render_icon(active_count=0).resize((256, 256))
    base_img.save(
        ico_path,
        format="ICO",
        sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
    )
    print(f"Generated {ico_path}")


if __name__ == "__main__":
    generate_ico()