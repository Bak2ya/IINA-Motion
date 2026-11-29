# Build and package IINA-Motion 2W.30

Copyright (c) 2026 BAK2YA. [GPL-3.0-only](LICENSE)

The root Python files are the engine and bridge. The IINA plugin source lives in `plugin/`. The checked-in `.iinaplgz` is an ordinary ZIP containing those four source files at its root.

From the repository root on macOS, rebuild the plugin if you have changed its source. The ZIP is rebuilt from scratch so old entries cannot survive.

```sh
python3 - <<'PY'
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

names = ("Info.json", "main.js", "preferences.html", "sidebar.html")
with ZipFile("IINA-Motion-2W.30.iinaplgz", "w", ZIP_DEFLATED) as archive:
    for name in names:
        archive.write(Path("plugin") / name, name)
PY
./Verify-Package.command --check
```

To build an Installer ZIP, regenerate its manifest from the distributed files and preserve the executable mode of the `.command` scripts.

```sh
shasum -a 256 ./*.py ./*.command ./*.iinaplgz ./plugin/* ./assets/*.jpg \
  ./README.md ./BUILD.md ./LICENSE ./THIRD_PARTY_NOTICES.md > SHA256SUMS
./Install-IINA-Motion.command --check
zip -X ../IINA-Motion-2W.30_Mac-Installer.zip \
  ./*.py ./*.command ./*.iinaplgz ./plugin/* ./assets/*.jpg \
  ./README.md ./BUILD.md ./LICENSE ./THIRD_PARTY_NOTICES.md ./SHA256SUMS
(cd .. && shasum -a 256 IINA-Motion-2W.30_Mac-Installer.zip > IINA-Motion-2W.30_Mac-Installer.zip.sha256)
```

Use a fresh destination for the ZIP. With the dependencies installed, run `./Verify-Video-Engine.command --check` for the video engine check. See the [installation and removal instructions](README.md#install-and-use) for the normal IINA setup. The external dependencies and their tested versions are listed in the [third-party notices](THIRD_PARTY_NOTICES.md).
