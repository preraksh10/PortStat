# Packaging: winget and Scoop

Both manifests point at the `PortStat.exe` attached to a GitHub release, so publish the release first.

## 1. Generate the manifests

```powershell
python packaging\make_manifests.py 1.0.0
```

This reads the SHA256 from the release's `SHA256SUMS.txt` and writes:

- `packaging/winget/manifests/p/preraksh10/PortStat/1.0.0/` (3 YAML files)
- `packaging/scoop/portstat.json`

Commit them to `develop` so the next release can reuse them.

## 2. winget (`winget install preraksh10.PortStat`)

1. Validate locally: `winget validate packaging\winget\manifests\p\preraksh10\PortStat\1.0.0`
2. Optional local test (needs admin once: `winget settings --enable LocalManifestFiles`):
   `winget install --manifest packaging\winget\manifests\p\preraksh10\PortStat\1.0.0`
3. Fork [microsoft/winget-pkgs](https://github.com/microsoft/winget-pkgs), copy the version folder to the same path under `manifests/`, and open a pull request titled `New package: preraksh10.PortStat version 1.0.0`.
4. Microsoft's bots validate and scan the exe; a moderator merges it, usually within a few days.

For later versions, [wingetcreate](https://github.com/microsoft/winget-create) automates this:
`wingetcreate update preraksh10.PortStat --version 1.1.0 --urls <exe url> --submit`.

## 3. Scoop (`scoop install portstat`)

**Fastest: your own bucket** (no review). Create a public repo named `scoop-bucket`, add `bucket/portstat.json`, then users run:

```powershell
scoop bucket add preraksh10 https://github.com/preraksh10/scoop-bucket
scoop install preraksh10/portstat
```

**Wider reach: the Extras bucket.** Open a pull request adding `bucket/portstat.json` to [ScoopInstaller/Extras](https://github.com/ScoopInstaller/Extras). Extras usually expects a project with some users and stars, so start with your own bucket. `checkver` and `autoupdate` are already set, so their bots pick up new releases automatically.

Note: Scoop installs each version in its own folder, so `config.json` (pinned ports, window size) resets after `scoop update`. The manifest's `notes` tells users this.
