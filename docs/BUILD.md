# Build IINA-Motion from source

Copyright (c) 2026 BAK2YA. [GPL-3.0-only](../LICENSE)

**Plus** is the name BAK2YA gave to a custom interpolation configuration for IINA-Motion. BAK2YA modified and tuned the motion analysis settings and the way IINA-Motion supplies interpolated frames. The upstream MVTools software is unchanged. Plus is not an official MVTools product or version name.

This guide covers v0.6.0 beta. The QHD Plus path uses the FFmpeg h264_videotoolbox encoder and requires hardware H.264 encoding. Validate the 3-second video batches, original-track fallback and audio continuity on IINA before publishing.

Start in the Git checkout or source archive of IINA-Motion. The build uses Python 3.10+ and its standard library. The checkout supplies the packager at `scripts/build-installer.py`, engine and bridge in `src/engine/`, IINA plugin in `src/plugin/`, and Installer commands in `scripts/`.

```sh
python3 -B scripts/build-installer.py dist
```

Choose a new directory for each build. The packager creates a local Installer ZIP and an adjacent `.sha256` file. It builds the plugin archive from its four source files, creates a single Installer folder with the offline guide, install and uninstall commands, and license at its root. The engine, plugin, tools and documentation sit below `Resources/`. The packaging list includes the product source, named user commands and public documentation.

Verify the outer checksum from the output directory with `shasum -a 256 -c IINA-Motion-v0.6.0_Mac-Installer.zip.sha256`. Then expand the entire archive and run the following commands from the extracted folder.

```sh
shasum -a 256 -c Resources/SHA256SUMS
./Install-IINA-Motion.command --check
./Resources/tools/Verify-Package.command --check
./Resources/tools/Verify-Video-Engine.command --no-pause
```

The video-engine check requires the tools listed in the [third-party notices](THIRD_PARTY_NOTICES.md). The file named `Resources/SHA256SUMS` covers this extracted package. The adjacent `.zip.sha256` covers this local ZIP. Published assets each have their own checksum on [GitHub Releases](https://github.com/Bak2ya/IINA-Motion/releases). Keep published archives and checksums paired with their original release.

See the [installation and recovery guide](README.en.md#install-use-and-recover), [한국어 안내](../README.md#설치와-복구), and the [engineering case study](TECHNICAL_OVERVIEW.md) ([한국어](TECHNICAL_OVERVIEW.ko.md)).
