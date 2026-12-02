"""Generate winget and Scoop manifests for a published GitHub release.

Run after the release workflow has published ``PortStat.exe``:

    python packaging/make_manifests.py 1.0.0

It downloads the release's ``SHA256SUMS.txt``, then writes:

    packaging/winget/manifests/p/preraksh10/PortStat/<version>/  (3 YAML files)
    packaging/scoop/portstat.json

See packaging/README.md for how to submit them.
"""

from __future__ import annotations

import json
import re
import sys
import urllib.request
from pathlib import Path

OWNER = "preraksh10"
REPO = "PortStat"
PACKAGE_ID = f"{OWNER}.PortStat"
WINGET_SCHEMA = "1.9.0"
HOMEPAGE = f"https://github.com/{OWNER}/{REPO}"
DESCRIPTION_SHORT = "See and stop what's using a port on Windows: a tray app for local dev servers."
DESCRIPTION_LONG = (
    "PortStat is a portable Windows system-tray app that lists every local server "
    "listening on a TCP port and lets you open, restart or stop it in one click. "
    "It stops reloaders that would respawn a server (nodemon, uvicorn --reload), "
    "stops Docker-published ports with docker stop, and never terminates critical "
    "Windows processes. Includes a CLI: portstat --list, portstat --kill 3000."
)
TAGS = ["port", "eaddrinuse", "netstat", "kill-port", "localhost", "developer-tools", "tray", "docker"]

HERE = Path(__file__).resolve().parent


def release_url(version: str, asset: str) -> str:
    return f"{HOMEPAGE}/releases/download/v{version}/{asset}"


def fetch_sha256(version: str) -> str:
    """Read the exe's SHA256 from the release's SHA256SUMS.txt."""
    with urllib.request.urlopen(release_url(version, "SHA256SUMS.txt"), timeout=30) as resp:
        text = resp.read().decode("utf-8")
    match = re.search(r"^([0-9a-fA-F]{64})\s+\*?PortStat\.exe\s*$", text, re.MULTILINE)
    if not match:
        raise SystemExit(f"PortStat.exe not found in SHA256SUMS.txt:\n{text}")
    return match.group(1).upper()


def winget_files(version: str, sha256: str) -> dict[str, str]:
    schema = f"https://aka.ms/winget-manifest.{{kind}}.{WINGET_SCHEMA}.schema.json"
    header = "# yaml-language-server: $schema={url}\n\n"
    common = f"PackageIdentifier: {PACKAGE_ID}\nPackageVersion: {version}\n"
    tags = "".join(f"- {tag}\n" for tag in TAGS)
    return {
        f"{PACKAGE_ID}.yaml": header.format(url=schema.format(kind="version"))
        + common
        + f"DefaultLocale: en-US\nManifestType: version\nManifestVersion: {WINGET_SCHEMA}\n",
        f"{PACKAGE_ID}.installer.yaml": header.format(url=schema.format(kind="installer"))
        + common
        + "InstallerType: portable\n"
        + "Commands:\n- portstat\n"
        + "MinimumOSVersion: 10.0.17763.0\n"
        + "Installers:\n"
        + "- Architecture: x64\n"
        + f"  InstallerUrl: {release_url(version, 'PortStat.exe')}\n"
        + f"  InstallerSha256: {sha256}\n"
        + f"ManifestType: installer\nManifestVersion: {WINGET_SCHEMA}\n",
        f"{PACKAGE_ID}.locale.en-US.yaml": header.format(url=schema.format(kind="defaultLocale"))
        + common
        + "PackageLocale: en-US\n"
        + f"Publisher: {OWNER}\n"
        + f"PublisherUrl: https://github.com/{OWNER}\n"
        + f"PublisherSupportUrl: {HOMEPAGE}/issues\n"
        + f"Author: {OWNER}\n"
        + "PackageName: PortStat\n"
        + f"PackageUrl: {HOMEPAGE}\n"
        + "License: MIT\n"
        + f"LicenseUrl: {HOMEPAGE}/blob/main/LICENSE\n"
        # JSON strings are valid YAML double-quoted scalars (the text contains ": ").
        + f"ShortDescription: {json.dumps(DESCRIPTION_SHORT)}\n"
        + f"Description: {json.dumps(DESCRIPTION_LONG)}\n"
        + "Moniker: portstat\n"
        + f"Tags:\n{tags}"
        + f"ReleaseNotesUrl: {HOMEPAGE}/releases/tag/v{version}\n"
        + f"ManifestType: defaultLocale\nManifestVersion: {WINGET_SCHEMA}\n",
    }


def scoop_manifest(version: str, sha256: str) -> dict[str, object]:
    return {
        "version": version,
        "description": DESCRIPTION_SHORT,
        "homepage": HOMEPAGE,
        "license": "MIT",
        "url": release_url(version, "PortStat.exe"),
        "hash": sha256.lower(),
        "bin": [["PortStat.exe", "portstat"]],
        "shortcuts": [["PortStat.exe", "PortStat"]],
        "notes": "Settings (config.json) are stored next to PortStat.exe and reset when Scoop updates the app.",
        "checkver": {"github": HOMEPAGE},
        "autoupdate": {
            "url": f"{HOMEPAGE}/releases/download/v$version/PortStat.exe",
            "hash": {"url": "$baseurl/SHA256SUMS.txt"},
        },
    }


def main() -> int:
    if len(sys.argv) != 2 or not re.fullmatch(r"\d+\.\d+\.\d+", sys.argv[1]):
        print(__doc__)
        return 2
    version = sys.argv[1]
    sha256 = fetch_sha256(version)

    winget_dir = HERE / "winget" / "manifests" / "p" / OWNER / "PortStat" / version
    winget_dir.mkdir(parents=True, exist_ok=True)
    for name, content in winget_files(version, sha256).items():
        (winget_dir / name).write_text(content, encoding="utf-8", newline="\n")

    scoop_dir = HERE / "scoop"
    scoop_dir.mkdir(parents=True, exist_ok=True)
    (scoop_dir / "portstat.json").write_text(
        json.dumps(scoop_manifest(version, sha256), indent=4) + "\n", encoding="utf-8", newline="\n"
    )
    print(f"SHA256 {sha256}")
    print(f"Wrote {winget_dir}")
    print(f"Wrote {scoop_dir / 'portstat.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
