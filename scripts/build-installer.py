#!/usr/bin/env python3
"""Build a local Installer from the public IINA-Motion source tree."""

import argparse
import hashlib
import re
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
    'BUILD.md', 'README.en.md', 'RELEASE_NOTES.md', 'TECHNICAL_OVERVIEW.md',
    'TECHNICAL_OVERVIEW.ko.md', 'THIRD_PARTY_NOTICES.md',
)
DIAGRAMS = ('architecture', 'benchmark', 'flow', 'frames', 'transport')


def stage_installer(stage):
    """Place the user entry points at the root and assemble their resources."""
    sources = {Path('Resources/engine') / name: ENGINE / name for name in (*RUNTIME_FILES, 'bridge_install.py')}
    sources.update({Path('Resources/plugin') / name: PLUGIN / name for name in PLUGIN_FILES})
    for name in COMMANDS:
        directory = Path('.') if name in ('Install-IINA-Motion.command', 'Uninstall-IINA-Motion.command') else Path('Resources/tools')
        sources[directory / name] = REPO / 'scripts' / name
    sources[Path('0_START_HERE.html')] = REPO / 'docs' / '0_START_HERE.html'
    sources[Path('LICENSE')] = REPO / 'LICENSE'
    for name in ('README.md', 'CHANGELOG.md'):
        sources[Path('Resources/docs') / name] = REPO / name
    for name in DOCS:
        sources[Path('Resources/docs') / name] = REPO / 'docs' / name
    for diagram in DIAGRAMS:
        for language in ('en', 'ko'):
            for extension in ('png', 'svg'):
                path = Path('docs/images') / f'{diagram}-{language}.{extension}'
                sources[Path('Resources') / path] = REPO / path

    for relative, source in sources.items():
        if source.is_symlink() or not source.is_file():
            raise ValueError(f'Expected a regular source file at {source.relative_to(REPO)}')
        target = stage / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)

    for guide in (stage / 'Resources/docs').glob('*.md'):
        content = guide.read_text(encoding='utf-8')
        if guide.name in ('README.md', 'CHANGELOG.md'):
            content = content.replace('](docs/', '](')
        content = re.sub(r'\]\(\.\./(README\.md|CHANGELOG\.md)', r'](\1', content)
        content = content.replace('](../src/engine/', '](../engine/').replace('](../src/plugin/', '](../plugin/')
        content = re.sub(r'\]\((?:\.\./)?LICENSE\)', '](../../LICENSE)', content)
        guide.write_text(content, encoding='utf-8')

    plugin_archive = Path('Resources/plugin') / PLUGIN_ARCHIVE
    with ZipFile(stage / plugin_archive, 'x', ZIP_DEFLATED) as archive:
        for name in PLUGIN_FILES:
            archive.write(stage / 'Resources/plugin' / name, name)

    files = sorted((*sources, plugin_archive))
    (stage / 'Resources/SHA256SUMS').write_text(''.join(
        f'{hashlib.sha256((stage / name).read_bytes()).hexdigest()}  {name.as_posix()}\n'
        for name in files
    ), encoding='utf-8')
    return [*files, Path('Resources/SHA256SUMS')]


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
        subprocess.run([sys.executable, '-B', str(stage / 'Resources/engine/bridge_install.py'), 'check'], check=True)
        name = 'IINA-Motion-v0.5.1_Mac-Installer.zip'
        archive_path = work / name
        with ZipFile(archive_path, 'x', ZIP_DEFLATED) as archive:
            for relative in files:
                archive.write(stage / relative, (Path('IINA-Motion_Mac-Installer') / relative).as_posix())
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
