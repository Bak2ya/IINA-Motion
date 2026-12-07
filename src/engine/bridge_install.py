"""Install or restore the user-owned IINA-Motion runtime and recover startup."""
import argparse
import ast
from contextlib import contextmanager
import json
import os
import re
from pathlib import Path
import shutil
import tempfile
from datetime import datetime
from hashlib import sha256
from zipfile import ZipFile

import bridge_manager_2u as manager
from motion_admin import Installation, PLUGIN_IDS, RECEIPT, load_json

SOURCE = Path(__file__).resolve().parent
PLUGIN_ARCHIVE = 'IINA-Motion-2W.52.iinaplgz'
RUNTIME_FILES = (
    'bridge_manager_2u.py', 'bridge_runtime_preflight.py', 'bridge_long_audio.py',
    'bridge_adaptive_video.py', 'bridge_video_windows.py', 'bridge_indexed_video.py',
    'source_cadence.py', 'frame_timeline.py', 'resource_budget.py',
    'experiment2u_integrated.py', 'experiment2e_playhead.py', 'experiment2h_request_gate.py',
    'experiment2d_r3.py', 'experiment2d_r32_audio_ab.py', 'experiment2d_r33.py',
    'frame_cadence_audit.py', 'steady_playback_audit.py', 'sustain_certificate.py',
    'motion_diagnostics.py', 'motion_admin.py',
)


def plugin_files(source):
    sibling = source.parent / "plugin"
    return sibling if source.name == "engine" else source / "plugin"


def check_package(source=SOURCE):
    for name in RUNTIME_FILES:
        ast.parse((source / name).read_bytes(), filename=name)
    plugin_dir = plugin_files(source)
    archive = plugin_dir / PLUGIN_ARCHIVE if source.name == 'engine' else source / PLUGIN_ARCHIVE
    with ZipFile(archive) as plugin:
        expected = {'Info.json', 'main.js', 'sidebar.html', 'preferences.html'}
        if set(plugin.namelist()) != expected or plugin.testzip() is not None:
            raise ValueError('plugin_archive')
        if json.loads(plugin.read('Info.json'))['version'] != '0.5.0':
            raise ValueError('plugin_version')
        for name in expected:
            if plugin.read(name) != (plugin_dir / name).read_bytes():
                raise ValueError('plugin_source_mismatch')


@contextmanager
def maintenance():
    with manager.lock():
        if manager.get_current():
            raise manager.BridgeError('active_session')
        yield


def archive_root():
    root = manager.HOME / 'runtime-backups'
    return manager.private_directory(root, create=True)


def archive_runtime():
    if not manager.RUNTIME.exists() and not manager.RUNTIME.is_symlink():
        return None
    manager.private_directory(manager.RUNTIME)
    base = archive_root()
    backup = base / datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    os.replace(manager.RUNTIME, backup)
    return backup


def swap_runtime(replacement):
    backup = archive_runtime()
    try:
        os.replace(replacement, manager.RUNTIME)
    except OSError:
        if backup is not None:
            os.replace(backup, manager.RUNTIME)
        raise


def install(source=SOURCE):
    receipt = {'schema':1,'revision':manager.REVISION,'engine_display_version':manager.ENGINE_DISPLAY_VERSION,
               'plugin_version':'0.5.0',
               'sha256':{name:sha256((source/name).read_bytes()).hexdigest() for name in RUNTIME_FILES},
               'plugin_sha256':{name:sha256((plugin_files(source)/name).read_bytes()).hexdigest()
                                for name in ('Info.json','main.js','preferences.html','sidebar.html')}}
    with maintenance():
        if manager.RUNTIME.exists() or manager.RUNTIME.is_symlink():
            manager.private_directory(manager.RUNTIME)
        if all(not (manager.RUNTIME / name).is_symlink() and (manager.RUNTIME / name).is_file() and
               (manager.RUNTIME / name).read_bytes() == (source / name).read_bytes()
               for name in RUNTIME_FILES) and manager.read_json(manager.RUNTIME/RECEIPT)==receipt:
            return False
        with tempfile.TemporaryDirectory(prefix='.motion-install-', dir=manager.HOME) as folder:
            staging = Path(folder) / 'runtime'
            staging.mkdir(mode=0o700)
            for name in RUNTIME_FILES:
                shutil.copyfile(source / name, staging / name)
                (staging / name).chmod(0o600)
            manager.atomic_json(staging/RECEIPT,receipt)
            swap_runtime(staging)
            return True


def verified_files(folder, hashes):
    if not isinstance(hashes, dict) or not hashes:
        return False
    for name, expected in hashes.items():
        if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_]+\.(?:py|js|json|html)', name):
            return False
        path = folder / name
        if (path.is_symlink() or not path.is_file() or path.stat().st_uid != os.getuid()
                or sha256(path.read_bytes()).hexdigest() != expected):
            return False
    return True


def rollback(plugin=None):
    with maintenance():
        backups = sorted(path for path in archive_root().iterdir()
                         if re.fullmatch(r'[0-9]{8}-[0-9]{6}-[0-9]{6}', path.name))
        if not backups:
            raise manager.BridgeError('no_backup')
        previous = manager.private_directory(backups[-1])
        receipt = load_json(previous / RECEIPT)
        hashes = receipt.get('sha256')
        required = {'bridge_manager_2u.py', 'experiment2u_integrated.py', 'bridge_runtime_preflight.py'}
        if (not isinstance(hashes, dict) or not required <= hashes.keys()
                or set(hashes) != {path.name for path in previous.glob('*.py')}
                or not verified_files(previous, hashes)):
            raise manager.BridgeError('backup_integrity')
        if plugin is not None:
            files = receipt.get('plugin_sha256')
            if (not isinstance(files, dict) or set(files) != {'Info.json','main.js','preferences.html','sidebar.html'}
                    or not verified_files(plugin, files)):
                raise manager.BridgeError('backup_plugin_mismatch')
        swap_runtime(previous)


def uninstall():
    with maintenance():
        return archive_runtime() is not None


def recover_startup_plugin(installation):
    """Move the affected plugin away before IINA evaluates its entry point."""
    identifier = PLUGIN_IDS[0]
    plugin = installation.plugins / (identifier + '.iinaplugin')
    if not plugin.exists() and not plugin.is_symlink():
        return None
    if not installation.owned(plugin) or not plugin.is_dir():
        raise manager.BridgeError('startup_recovery_path')
    info = load_json(plugin / 'Info.json')
    if info.get('identifier') != identifier or info.get('version') != '0.4.26':
        return None
    if installation.app_running():
        raise manager.BridgeError('startup_recovery_app_running')
    recovery = installation.recovery
    if (recovery.is_symlink() or (recovery.exists() and not installation.owned(recovery))
            or not installation.owned(recovery.parent)):
        raise manager.BridgeError('startup_recovery_path')
    recovery.mkdir(mode=0o700, exist_ok=True)
    backup = Path(tempfile.mkdtemp(prefix='startup-0.4.26-', dir=recovery))
    destination = backup / plugin.name
    try:
        plugin.rename(destination)
    except OSError:
        backup.rmdir()
        raise
    return destination


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('check','install','uninstall','rollback','recover-startup'))
    action = parser.parse_args().action
    os.umask(0o077)
    try:
        if action in ('check','install','recover-startup'):
            check_package()
        if action == 'check':
            print('2W.52 패키지 · Python 구문 · 플러그인 대조 통과')
        elif action == 'install':
            if manager.standalone_preflight() != 0:
                return 3
            if install():
                print(f'{manager.REVISION} 보조 엔진을 설치했습니다.')
            else:
                print(f'{manager.REVISION} 보조 엔진이 이미 준비되어 있습니다.')
        elif action == 'recover-startup':
            backup = recover_startup_plugin(Installation(Path.home()))
            if backup:
                print(f'시작 오류가 발생하는 이전 플러그인을 백업했습니다.\n{backup}')
        elif action == 'uninstall':
            print('보조 엔진을 백업 폴더로 이동했습니다.' if uninstall() else '설치된 보조 엔진이 없습니다.')
        else:
            installation = Installation(Path.home())
            plugin = installation.plugins / (PLUGIN_IDS[0] + '.iinaplugin')
            if not installation.owned(plugin) or installation.app_running():
                raise manager.BridgeError('rollback_precondition')
            rollback(plugin)
            print('직전 보조 엔진으로 복원했습니다. ZIP의 복원 안내를 확인해 주세요.')
    except manager.BridgeError as error:
        print({'active_session':'IINA에서 보간을 끄고 정리 완료 후 다시 실행해 주세요.',
               'no_backup':'복원할 이전 보조 엔진이 없습니다.',
               'backup_integrity':'이전 엔진 백업의 무결성을 확인할 수 없습니다. 이전 Installer로 복원해 주세요.',
               'backup_plugin_mismatch':'이전 엔진과 현재 플러그인의 짝이 다릅니다. 이전 Installer로 두 구성요소를 함께 설치해 주세요.',
               'rollback_precondition':'IINA를 종료하고 이전 Installer로 엔진과 플러그인을 함께 복원해 주세요.',
               'startup_recovery_app_running':'IINA를 종료한 뒤 설치기를 다시 실행해 주세요.',
               'startup_recovery_path':'기존 플러그인 또는 백업 폴더의 소유 관계를 확인할 수 없습니다.'
               }.get(str(error),'보조 엔진 작업에 실패했습니다.'))
        return 2
    except (OSError, ValueError, SyntaxError) as error:
        print(f'보조 엔진 작업에 실패했습니다 ({type(error).__name__}).')
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
