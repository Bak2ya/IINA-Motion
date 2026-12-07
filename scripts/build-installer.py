#!/usr/bin/env python3
"""Build a local Installer from the public IINA-Motion source tree."""

import argparse
import hashlib
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from zipfile import ZIP_DEFLATED, ZipFile

REPO = Path(__file__).resolve().parents[1]
ENGINE = REPO / 'src' / 'engine'
PLUGIN = REPO / 'src' / 'plugin'
sys.path.insert(0, str(ENGINE))
from bridge_install import PLUGIN_ARCHIVE, RUNTIME_FILES

PLUGIN_FILES = ('Info.json', 'main.js', 'preferences.html', 'sidebar.html')
COMMANDS = (
    'Check-Bridge-Connection.command', 'Check-IINA-Motion-Status.command',
    'Install-Bridge.command', 'Install-IINA-Motion.command', 'Review-Bridge-Failure.command',
    'Uninstall-Bridge.command', 'Uninstall-IINA-Motion.command', 'Verify-Package.command',
    'Verify-Video-Engine.command',
)
DOCS = (
    'BUILD.md', 'README.ko.md', 'RELEASE_NOTES.md', 'TECHNICAL_OVERVIEW.md',
    'TECHNICAL_OVERVIEW.ko.md', 'THIRD_PARTY_NOTICES.md',
)
DIAGRAMS = ('architecture', 'benchmark', 'flow', 'frames', 'transport')


def stage_installer(stage):
    """Lay out the flat installer runtime and retain the public documentation tree."""
    sources = {Path(name): ENGINE / name for name in (*RUNTIME_FILES, 'bridge_install.py')}
    sources.update({Path('plugin') / name: PLUGIN / name for name in PLUGIN_FILES})
    sources.update({Path(name): REPO / 'scripts' / name for name in COMMANDS})
    for name in ('README.md', 'LICENSE', 'CHANGELOG.md', *(f'docs/{doc}' for doc in DOCS)):
        sources[Path(name)] = REPO / name
    for diagram in DIAGRAMS:
        for language in ('en', 'ko'):
            for extension in ('png', 'svg'):
                path = Path('docs/images') / f'{diagram}-{language}.{extension}'
                sources[path] = REPO / path

    for relative, source in sources.items():
        if source.is_symlink() or not source.is_file():
            raise ValueError(f'Expected a regular source file at {source.relative_to(REPO)}')
        target = stage / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)

    for name in ('TECHNICAL_OVERVIEW.md', 'TECHNICAL_OVERVIEW.ko.md'):
        guide = stage / 'docs' / name
        content = guide.read_text(encoding='utf-8')
        content = content.replace('](../src/engine/', '](../').replace('](../src/plugin/', '](../plugin/')
        guide.write_text(content, encoding='utf-8')

    with ZipFile(stage / PLUGIN_ARCHIVE, 'x', ZIP_DEFLATED) as archive:
        for name in PLUGIN_FILES:
            archive.write(stage / 'plugin' / name, name)

    files = sorted((*sources, Path(PLUGIN_ARCHIVE)))
    (stage / 'SHA256SUMS').write_text(''.join(
        f'{hashlib.sha256((stage / name).read_bytes()).hexdigest()}  {name.as_posix()}\n'
        for name in files
    ), encoding='utf-8')
    return [*files, Path('SHA256SUMS')]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path, help='New directory for the ZIP and its SHA-256 file')
    args = parser.parse_args()
    output = args.output.absolute()
    if output.exists() or output.is_symlink():
        parser.error('choose a new output directory')

    with tempfile.TemporaryDirectory(prefix='iina-motion-build-') as temp:
        work = Path(temp)
        stage = work / 'stage'
        files = stage_installer(stage)
        subprocess.run([sys.executable, '-B', str(stage / 'bridge_install.py'), 'check'], check=True)
        name = PLUGIN_ARCHIVE.removesuffix('.iinaplgz') + '_Mac-Installer.local.zip'
        archive_path = work / name
        with ZipFile(archive_path, 'x', ZIP_DEFLATED) as archive:
            for relative in files:
                archive.write(stage / relative, relative.as_posix())
        checksum = f'{hashlib.sha256(archive_path.read_bytes()).hexdigest()}  {name}\n'

        output.mkdir()
        try:
            shutil.copyfile(archive_path, output / name)
            (output / (name + '.sha256')).write_text(checksum, encoding='utf-8')
        except OSError:
            for path in (output / name, output / (name + '.sha256')):
                path.unlink(missing_ok=True)
            output.rmdir()
            raise
    print(output / name)


if __name__ == '__main__':
    main()
