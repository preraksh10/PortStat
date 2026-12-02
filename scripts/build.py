"""Build the portable PortStat.exe with Nuitka and write SHA256SUMS.txt.

Usage (from the project root):
    .venv\\Scripts\\python.exe scripts\\build.py

Output goes to ``build/``: ``PortStat.exe`` and ``SHA256SUMS.txt``.
Nuitka needs a C compiler. If Visual Studio Build Tools are not installed it
downloads MinGW64 automatically on first use (``--assume-yes-for-downloads``).
"""

from __future__ import annotations

import hashlib
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUILD_DIR = ROOT / "build"
EXE_NAME = "PortStat.exe"


def read_version() -> str:
    """Read ``__version__`` from ``src/__init__.py`` without importing the app."""
    text = (ROOT / "src" / "__init__.py").read_text(encoding="utf-8")
    match = re.search(r'^__version__\s*=\s*"([^"]+)"', text, re.MULTILINE)
    if not match:
        raise SystemExit("Could not find __version__ in src/__init__.py")
    return match.group(1)


def nuitka_command(version: str) -> list[str]:
    """Nuitka arguments for a single-file, console-attaching Windows build."""
    numeric = re.match(r"\d+(\.\d+){0,3}", version)
    file_version = numeric.group(0) if numeric else "0.0.0"
    return [
        sys.executable,
        "-m",
        "nuitka",
        str(ROOT / "portstat.py"),
        "--onefile",
        # 'attach' prints CLI output (--list/--kill/--version) in a terminal,
        # and opens no console window when started from Explorer or at login.
        "--windows-console-mode=attach",
        "--enable-plugin=tk-inter",
        f"--windows-icon-from-ico={ROOT / 'assets' / 'icon.ico'}",
        f"--output-dir={BUILD_DIR}",
        f"--output-filename={EXE_NAME}",
        "--product-name=PortStat",
        f"--product-version={file_version}",
        f"--file-version={file_version}",
        "--file-description=PortStat - local TCP port manager",
        "--copyright=MIT License",
        "--assume-yes-for-downloads",
        "--remove-output",
    ]


def write_checksums(exe_path: Path) -> Path:
    """Write ``SHA256SUMS.txt`` in the format ``sha256sum -c`` understands."""
    digest = hashlib.sha256(exe_path.read_bytes()).hexdigest()
    sums_path = exe_path.with_name("SHA256SUMS.txt")
    sums_path.write_text(f"{digest}  {exe_path.name}\n", encoding="utf-8")
    return sums_path


def main() -> int:
    version = read_version()
    print(f"Building PortStat {version} ...", flush=True)
    BUILD_DIR.mkdir(exist_ok=True)
    result = subprocess.run(nuitka_command(version), cwd=ROOT, check=False)
    if result.returncode != 0:
        return result.returncode

    exe_path = BUILD_DIR / EXE_NAME
    if not exe_path.exists():
        print(f"Build finished but {exe_path} is missing", file=sys.stderr)
        return 1
    sums_path = write_checksums(exe_path)
    size_mb = exe_path.stat().st_size / (1024 * 1024)
    print(f"Built {exe_path} ({size_mb:.1f} MB)")
    print(f"Wrote {sums_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
