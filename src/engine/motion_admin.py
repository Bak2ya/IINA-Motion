"""Read-only inventory and exact-path, reversible IINA-Motion removal."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time

from bridge_runtime_preflight import BRIDGE_PATH, find_ffms_plugin

PLUGIN_IDS = ('com.bak2ya.iina-motion-exp2e-playhead', 'com.bak2ya.iina-motion-interpolation')
SESSION = re.compile(r'[0-9a-f]{24}')
PLUGIN_VERSION = '0.5.0'
REVISION = '2W.52'
TOOLS = ('python3', 'ffmpeg', 'ffprobe', 'vspipe', 'vapoursynth')
RECEIPT = 'install-receipt.json'


def load_json(file):
    try:
        if file.is_symlink() or file.stat().st_size > 1_000_000:
            return {}
        result = json.loads(file.read_text())
        return result if isinstance(result, dict) else {}
    except (ValueError, OSError, UnicodeError):
        return {}


def dependencies():
    result = {name: shutil.which(name, path=BRIDGE_PATH) is not None for name in TOOLS}
    result['ffms2'] = find_ffms_plugin() is not None
    result['mvtools'] = any(any(Path(prefix,'opt','vapoursynth-mvtools').glob('lib/**/*mvtools.dylib'))
                           for prefix in ('/opt/homebrew','/usr/local'))
    return result


def process_alive(pid):
    if type(pid) is not int or pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def remove_session_cursor(ready, cursor):
    installation = Installation(Path.home())
    session = ready.parent.name
    if not SESSION.fullmatch(session):
        return
    folder = installation.bridge / 'sessions' / session
    expected = installation.plugins / '.data' / PLUGIN_IDS[0] / ('motion-cursor-' + session + '.json')
    if (ready == folder / 'ready.json' and cursor == expected and installation.owned(folder)
            and installation.owned(cursor) and cursor.is_file()):
        cursor.unlink(missing_ok=True)


def worker_matches(pid, runtime, session):
    command = subprocess.run(['/bin/ps', '-ww', '-p', str(pid), '-o', 'command='],
                             capture_output=True, text=True, timeout=4)
    if command.returncode == 1 and not command.stdout.strip():
        return False
    if command.returncode != 0:
        raise RuntimeError('보조 프로세스 상태를 확인할 수 없습니다.')
    return (str(runtime / 'experiment2u_integrated.py') in command.stdout and
            '--bridge-ready-file ' + str(session / 'ready.json') + ' ' in command.stdout)


class Installation:
    def __init__(self, user_home):
        self.home = Path(user_home)
        self.support = self.home/'Library'/'Application Support'
        self.bridge = self.support/'IINA-Motion-Bridge'
        self.runtime = self.bridge/'runtime'
        self.legacy = self.support/'IINA-Motion'
        self.plugins = self.support/'com.colliderli.iina'/'plugins'
        self.recovery = self.support/'IINA-Motion-Recovery'

    def parents_safe(self, path):
        try:
            for parent in path.relative_to(self.home).parents:
                p = self.home/parent
                if p.is_symlink() or not p.is_dir():
                    return False
            return True
        except (OSError, ValueError):
            return False

    def owned(self, path):
        if not self.parents_safe(path):
            return False
        try:
            mode = path.lstat()
            return mode.st_uid == os.getuid() and (stat.S_ISREG(mode.st_mode) or stat.S_ISDIR(mode.st_mode))
        except (OSError, ValueError):
            return False

    def app_running(self):
        status = subprocess.run(['/usr/bin/pgrep', '-u', str(os.getuid()), '-x', 'IINA'],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=4).returncode
        if status not in (0, 1):
            raise RuntimeError('IINA 실행 여부를 확인할 수 없습니다.')
        return status == 0

    def active(self):
        current = self.bridge/'current.json'
        if not self.parents_safe(current):
            if self.bridge.is_symlink():
                raise RuntimeError('현재 브리지 경로는 심볼릭 링크입니다.')
            return None
        if not self.owned(current):
            if current.exists() or current.is_symlink():
                raise RuntimeError('현재 작업 상태 파일의 소유 관계를 확인할 수 없습니다.')
            return None
        entry = load_json(current)
        if not SESSION.fullmatch(str(entry.get('session',''))) or type(entry.get('pid')) is not int or entry['pid'] <= 1:
            raise RuntimeError('현재 작업 상태 파일을 확인할 수 없습니다.')
        return entry if process_alive(entry['pid']) and worker_matches(
            entry['pid'], self.runtime, self.bridge/'sessions'/entry['session']) else None

    def inventory(self):
        rows = []
        def add(path, ownership, label, optional=False, enabled=True):
            if not self.parents_safe(path):
                return
            if not path.exists() and not path.is_symlink():
                return
            owned = self.owned(path)
            rows.append({'path':path, 'ownership':ownership if owned or ownership=='공용' else '소유 불명확',
                         'label':label, 'move':ownership=='전용' and owned and enabled, 'optional':optional})

        if self.owned(self.plugins):
            for package in sorted(self.plugins.iterdir()):
                known_name = any(package.name in (identifier+'.iinaplugin',identifier+'.iinaplugin-dev')
                                 for identifier in PLUGIN_IDS)
                is_temp = bool(re.fullmatch(r'\.temp\.[0-9A-Fa-f-]{36}',package.name))
                if not (known_name or is_temp):
                    continue
                info = load_json(package/'Info.json') if self.owned(package) else {}
                matches = info.get('identifier') in PLUGIN_IDS
                if is_temp and not matches:
                    continue
                add(package, '전용' if matches else '소유 불명확', '플러그인' if known_name else 'IINA 임시 패키지')
        elif self.plugins.exists() or self.plugins.is_symlink():
            add(self.plugins, '소유 불명확', 'IINA 플러그인 경로', enabled=False)

        for identifier in PLUGIN_IDS:
            add(self.plugins/'.data'/identifier, '전용', '플러그인 데이터', optional=True)
            add(self.plugins/'.preferences'/(identifier+'.plist'), '전용', '플러그인 설정', optional=True)
        receipt_file = self.runtime/RECEIPT
        receipt = load_json(receipt_file) if self.owned(receipt_file) else {}
        runtime_marker = self.runtime/'bridge_manager_2u.py'
        expected = False
        if self.owned(runtime_marker) and runtime_marker.is_file():
            with runtime_marker.open('rb') as f:
                expected = b'IINA-Motion' in f.read(1200)
        add(self.runtime,'전용' if expected else '소유 불명확','엔진 실행 파일')
        add(self.bridge/'current.json','전용','엔진 상태')
        add(self.bridge/'runtime-check','전용','런타임 사전검사 캐시')
        add(self.bridge/'last_failure.json','전용','브리지 오류 기록',optional=True)
        add(self.bridge/'runtime-backups','전용','직전 엔진 백업',enabled=False)
        add(self.legacy/'bridge-backup','전용','과거 실험 백업',enabled=False)
        for name in ('last-setup.log','last-result.txt'):
            add(self.legacy/name,'전용','과거 실험 진단',optional=True)
        sessions = self.bridge/'sessions'
        if self.owned(sessions):
            for directory in sorted(sessions.iterdir()):
                if not SESSION.fullmatch(directory.name) or not self.owned(directory):
                    add(directory,'소유 불명확','확인되지 않은 세션 항목',enabled=False)
                    continue
                for name in ('ready.json','stop.signal','vs-config','progress.json','source-info.json'):
                    add(directory/name,'전용','세션 임시 상태')
                for item in sorted(directory.iterdir()):
                    if re.fullmatch(r'media-[a-z0-9_]{8}',item.name):
                        add(item,'전용','세션 HLS 캐시')
                for name in ('results','execution.log'):
                    add(directory/name,'전용','세션 로그',optional=True)
        for directory in (self.home/'Library'/'LaunchAgents',self.home/'Library'/'Caches',self.legacy,self.bridge):
            if self.owned(directory):
                for item in directory.iterdir():
                    if item.name in ('runtime','runtime-backups','runtime-check','current.json','last_failure.json','sessions','bridge.lock',
                                     'bridge-backup','last-setup.log','last-result.txt'):
                        continue
                    if directory in (self.legacy,self.bridge) or re.search(r'iina[-_. ]?motion',item.name,re.I):
                        add(item,'소유 불명확','확인되지 않은 항목',enabled=False)
        add(self.recovery,'전용','제거 복구본',enabled=False)
        return rows, receipt

    def statuses(self, rows, receipt, deps):
        problems = []
        plugins = [r['path'] for r in rows if r['label']=='플러그인' and r['move']]
        engine = next((r for r in rows if r['path']==self.runtime),None)
        if any(r['ownership']=='소유 불명확' and r['label'] in ('플러그인','엔진 실행 파일','IINA 플러그인 경로')
               for r in rows):
            problems.append('손상된 설치 또는 소유 확인 필요')
        for plugin in plugins:
            files=('Info.json','main.js','preferences.html','sidebar.html')
            if not all(self.owned(plugin/n) and (plugin/n).is_file() for n in ('Info.json','main.js')):
                problems.append('손상된 설치 · 플러그인 파일')
            if receipt and load_json(plugin/'Info.json').get('version') != receipt.get('plugin_version'):
                problems.append('부분 설치 · 플러그인과 엔진 버전이 다릅니다. 설치기를 다시 실행해 업데이트를 완료하세요.')
            elif receipt:
                hashes=receipt.get('plugin_sha256')
                if not isinstance(hashes,dict) or any(not self.owned(plugin/n) or not (plugin/n).is_file() or
                    sha256((plugin/n).read_bytes()).hexdigest()!=hashes.get(n) for n in files):
                    problems.append('손상된 설치 · 플러그인 무결성')
        if engine and engine['move']:
            hashes = receipt.get('sha256')
            expected = ('bridge_manager_2u.py','experiment2u_integrated.py','bridge_runtime_preflight.py')
            if not all(self.owned(self.runtime/name) and (self.runtime/name).is_file() for name in expected):
                problems.append('손상된 설치')
            elif (receipt or (self.runtime/RECEIPT).exists()) and (
                not isinstance(hashes, dict) or not set(expected) <= hashes.keys() or
                any(not re.fullmatch(r'[a-z0-9_]+\.py', name) or not self.owned(self.runtime/name) or
                    not (self.runtime/name).is_file() or
                    sha256((self.runtime/name).read_bytes()).hexdigest()!=digest for name,digest in hashes.items())):
                problems.append('손상된 설치')
        if bool(engine) != bool(plugins):
            problems.append('부분 설치')
        elif not engine and not plugins and not problems:
            leftovers=any(r['move'] and not r['optional'] for r in rows)
            problems.append('구버전 잔여 설치' if leftovers else '완전 미설치 · 실행 구성 기준')
        elif engine and plugins and not problems:
            problems.append('정상 설치' if receipt else '정상 설치 구조 확인 · 설치 내역 도입 이전')
        if ((engine and receipt.get('revision') != REVISION) or
            any(load_json(p/'Info.json').get('version') != PLUGIN_VERSION for p in plugins) or
            any(r['optional'] and 'interpolation' in r['path'].name for r in rows)):
            problems.append('구버전 잔여 설치 또는 데이터')
        try:
            if self.active():
                problems.append('실행 중인 보조 엔진')
        except RuntimeError:
            problems.append('손상된 설치 · 엔진 상태 기록')
        if not all(deps.values()):
            problems.append('의존성 미충족 · ' + ', '.join(k for k,v in deps.items() if not v))
        return problems

    @contextmanager
    def locked_bridge(self):
        if not self.bridge.exists() and not self.bridge.is_symlink():
            yield
            return
        if not self.owned(self.bridge):
            raise RuntimeError('브리지 파일의 소유 관계를 확인할 수 없습니다.')
        fd = os.open(self.bridge/'bridge.lock', os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
        with os.fdopen(fd,'a+b') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            yield

    def stop_owned_worker(self):
        entry = self.active()
        if not entry:
            return
        session = self.bridge/'sessions'/entry['session']
        ready = load_json(session/'ready.json') if self.owned(session/'ready.json') else {}
        command = subprocess.run(['/bin/ps','-p',str(entry['pid']),'-o','command='],capture_output=True,
                                 text=True,timeout=4)
        if not self.owned(session) or command.returncode or str(self.runtime/'experiment2u_integrated.py') not in command.stdout:
            raise RuntimeError('보조 프로세스의 소유 관계를 확인할 수 없습니다.')
        if ready and ready.get('pid') != entry['pid']:
            raise RuntimeError('보조 프로세스와 세션 정보가 일치하지 않습니다.')
        path = session/'stop.signal'
        fd = os.open(path,os.O_WRONLY|os.O_CREAT|os.O_NOFOLLOW,0o600)
        os.close(fd)
        end = time.monotonic()+20
        while process_alive(entry['pid']) and time.monotonic()<end:
            time.sleep(.15)
        if process_alive(entry['pid']):
            raise RuntimeError('보조 엔진이 종료되지 않았습니다. 잠시 후 다시 실행해 주세요.')

    def remove(self, include_data, approved):
        if self.app_running():
            raise RuntimeError('IINA를 종료한 뒤 다시 실행해 주세요.')
        with self.locked_bridge():
            self.stop_owned_worker()
            rows,_ = self.inventory()
            if any(r['move'] and (include_data or not r['optional']) and r['path'] not in approved for r in rows):
                raise RuntimeError('제거 미리보기 이후 항목이 달라졌습니다. 다시 확인해 주세요.')
            targets = [r['path'] for r in rows if r['move'] and (include_data or not r['optional'])]
            if not targets:
                return None
            if self.recovery.is_symlink() or (self.recovery.exists() and not self.owned(self.recovery)):
                raise RuntimeError('복구 폴더의 소유 관계를 확인할 수 없습니다.')
            if self.recovery.parent.is_symlink() or not self.owned(self.recovery.parent):
                raise RuntimeError('복구 위치가 올바르지 않습니다.')
            self.recovery.mkdir(mode=0o700,exist_ok=True)
            prefix=datetime.now().strftime('%Y%m%d-%H%M%S-')
            backup=Path(tempfile.mkdtemp(prefix=prefix,dir=self.recovery))
            (backup/'RESTORE.txt').write_text(
                'IINA를 종료한 상태에서 필요한 항목을 원래 사용자 홈 아래의 동일한 상대 경로로 옮기세요.\n'
                '같은 경로에 새 파일이 있으면 먼저 확인하고 기존 파일을 덮어쓰지 마세요.\n')
            moved=[]
            try:
                for path in targets:
                    if self.app_running() or not self.owned(path):
                        raise RuntimeError('IINA 또는 설치 항목이 바뀌었습니다.')
                    saved=backup/path.relative_to(self.home)
                    saved.parent.mkdir(parents=True,exist_ok=True)
                    os.replace(path,saved)
                    moved.append((path,saved))
            except (OSError,RuntimeError):
                for path,saved in reversed(moved):
                    if not path.exists() and not path.is_symlink():
                        os.replace(saved,path)
                raise
            return backup


def display(installation, include_data):
    rows,receipt=installation.inventory()
    deps=dependencies()
    for state in installation.statuses(rows,receipt,deps):
        print(state)
    for row in rows:
        path='~/' + str(row['path'].relative_to(installation.home))
        action='복구 폴더로 이동' if row['move'] and (include_data or not row['optional']) else '유지'
        print(f"{action} · {row['ownership']} · {row['label']} · {path}")
    print('유지 · 공용 · IINA 앱, Homebrew와 Python/FFmpeg/VapourSynth, 전역 mpv 설정')
    print('유지 · 사용자 자료 · 원본 영상, NAS, 다운로드, ZIP과 소스')
    return {r['path'] for r in rows if r['move']}


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('mode',choices=('status','remove'))
    action=parser.add_mutually_exclusive_group()
    action.add_argument('--dry-run',action='store_true')
    action.add_argument('--apply',action='store_true')
    parser.add_argument('--include-settings-logs',action='store_true')
    args=parser.parse_args()
    if args.apply and args.mode!='remove':
        parser.error('--apply is for removal only')
    os.umask(0o077)
    installation=Installation(Path.home())
    try:
        if args.mode=='remove':
            print('제거 미리보기 · 설정과 로그를 함께 이동합니다.' if args.include_settings_logs else
                  '제거 미리보기 · 설정과 로그는 기본으로 유지합니다.')
        approved=display(installation,args.include_settings_logs)
        if not args.apply:
            return 0
        if not sys.stdin.isatty() or input('위 항목을 복구 폴더로 이동하려면 REMOVE를 입력하세요. ')!='REMOVE':
            print('제거를 취소했습니다.')
            return 1
        result=installation.remove(args.include_settings_logs,approved)
        print(f'복구 폴더: {result}' if result else '이동할 항목이 없습니다.')
        print('\n제거 후 재검사')
        display(installation,args.include_settings_logs)
        return 0
    except (RuntimeError,OSError,subprocess.SubprocessError) as error:
        print(str(error),file=sys.stderr)
        return 2


if __name__=='__main__':
    raise SystemExit(main())
