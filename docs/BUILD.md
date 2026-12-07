# Build IINA-Motion from source

Copyright (c) 2026 BAK2YA. [GPL-3.0-only](../LICENSE)

Start in the Git checkout or source archive of IINA-Motion. The build uses Python 3.10+ and its standard library. The checkout supplies the packager at `scripts/build-installer.py`, engine and bridge in `src/engine/`, IINA plugin in `src/plugin/`, and Installer commands in `scripts/`.

```sh
python3 -B scripts/build-installer.py dist
```

Choose a new directory for each build. The packager creates a local Installer ZIP and an adjacent `.sha256` file. It builds the plugin archive from its four source files, assembles the existing flat runtime layout and keeps the install, remove, recover and diagnostic commands at the ZIP root. The docs and diagrams remain in `docs/`. The packaging list includes the product source, named user commands and public documentation.

Verify the outer checksum from the output directory with `shasum -a 256 -c IINA-Motion-2W.52_Mac-Installer.local.zip.sha256`. Then expand the entire archive and run the following commands from the extracted folder.

```sh
shasum -a 256 -c SHA256SUMS
./Install-IINA-Motion.command --check
./Verify-Package.command --check
./Verify-Video-Engine.command --no-pause
```

The video-engine check requires the tools listed in the [third-party notices](THIRD_PARTY_NOTICES.md). The file named `SHA256SUMS` covers this extracted package. The adjacent `.zip.sha256` covers this local ZIP. Published assets each have their own checksum on [GitHub Releases](https://github.com/Bak2ya/IINA-Motion/releases). Keep published archives and checksums paired with their original release.

See the [installation and recovery guide](../README.md#install-use-and-recover), [한국어 안내](README.ko.md#설치와-복구), and the [engineering case study](TECHNICAL_OVERVIEW.md) ([한국어](TECHNICAL_OVERVIEW.ko.md)).
