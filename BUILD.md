# Build and package IINA-Motion 2W.52

Copyright (c) 2026 BAK2YA. [GPL-3.0-only](LICENSE)

The root Python files are the engine and bridge. The IINA plugin source lives in `plugin/`. The checked-in `.iinaplgz` is an ordinary ZIP containing those four source files at its root.

From the repository root on macOS, rebuild the plugin if you have changed its source. The ZIP is rebuilt from scratch so old entries cannot survive.

```sh
python3 - <<'PY'
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

names = ("Info.json", "main.js", "preferences.html", "sidebar.html")
with ZipFile("IINA-Motion-2W.52.iinaplgz", "w", ZIP_DEFLATED) as archive:
    for name in names:
        archive.write(Path("plugin") / name, name)
PY
```

To build a new Installer ZIP from the current source tree, regenerate its manifest from the distributed files and preserve the executable mode of the `.command` scripts. Include the documentation and diagram assets together so the local guide retains working relative links.

```sh
shasum -a 256 ./*.py ./*.command ./*.iinaplgz ./plugin/* \
  ./README.md ./README.ko.md ./BUILD.md ./RELEASE_NOTES.md \
  ./CHANGELOG.md ./TECHNICAL_OVERVIEW.md ./TECHNICAL_OVERVIEW.ko.md \
  ./LICENSE ./THIRD_PARTY_NOTICES.md ./assets/docs-2ya/* > SHA256SUMS
./Install-IINA-Motion.command --check
zip -X ../IINA-Motion-2W.52_Mac-Installer.zip \
  ./*.py ./*.command ./*.iinaplgz ./plugin/* \
  ./README.md ./README.ko.md ./BUILD.md ./RELEASE_NOTES.md \
  ./CHANGELOG.md ./TECHNICAL_OVERVIEW.md ./TECHNICAL_OVERVIEW.ko.md \
  ./LICENSE ./THIRD_PARTY_NOTICES.md ./assets/docs-2ya/* ./SHA256SUMS
(cd .. && shasum -a 256 IINA-Motion-2W.52_Mac-Installer.zip > IINA-Motion-2W.52_Mac-Installer.zip.sha256)
```

Use a fresh destination for the ZIP. The commands produce a new local build, not a byte-identical copy of a previously published release. Do not replace an existing public tag, Installer or release checksum with a locally regenerated archive. Documentation-only changes on the default branch do not require rebuilding the published Installer or changing the release tag.

With the dependencies installed, run `./Verify-Video-Engine.command` for the video engine check. See the [installation and removal instructions](README.md#install-use-and-recover) for the normal IINA setup. The external dependencies and their tested versions are listed in the [third-party notices](THIRD_PARTY_NOTICES.md).

For design and measurement background, read the [engineering case study](TECHNICAL_OVERVIEW.md) ([한국어](TECHNICAL_OVERVIEW.ko.md)).
