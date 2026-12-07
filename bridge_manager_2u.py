#!/usr/bin/env python3
"""IINA-Motion 2U opt-in 5min bridge manager.

No plist/launch agent, no global mpv settings, no modification of IINA.app or sources.
A single authenticated ephemeral local HLS session is started only on an explicit
IINA plugin button press. All persistent state stays in user-owned bridge directory.
"""
from __future__ import annotations
import argparse
import contextlib
import fcntl
from hashlib import sha256
import json
import math
import os
import re
from pathlib import Path
import secrets
import stat
import shutil
import subprocess
import sys
import tempfile
import time
from bridge_runtime_preflight import check_environment, categorize_vspipe, runtime_environment, runtime_fingerprint
from motion_admin import Installation, PLUGIN_IDS, load_json, worker_matches, remove_session_cursor
from motion_diagnostics import ReportError, active_snapshot, dependencies, report_document, write_zip

HOME = Path.home()/'Library'/'Application Support'/'IINA-Motion-Bridge'
RUNTIME = HOME/'runtime'
STATE = HOME/'sessions'
CURRENT = HOME/'current.json'
LOCK = HOME/'bridge.lock'
CODE = RUNTIME/'experiment2u_integrated.py'
LAST_FAILURE = HOME/'last_failure.json'
VERSION = '2W.4'
REVISION = '2W.52'
ENGINE_DISPLAY_VERSION = '2YA.v01'
SESSION_ID = re.compile(r'[0-9a-f]{24}')

class BridgeError(Exception):
    def __init__(self, code, media=None):
        super().__init__(code)
        self.media=media

def emit(**kwargs):
    print(json.dumps(kwargs, ensure_ascii=False, separators=(',',':')),flush=True)

def private_directory(path, *, create=False):
    """Validate private state directories, including their parents, before use."""
    if not path.is_relative_to(HOME):
        raise BridgeError('unsafe_state_path')
    if HOME.is_relative_to(Path.home()):
        for ancestor in HOME.relative_to(Path.home()).parents:
            parent = Path.home() / ancestor
            if parent.is_symlink():
                raise BridgeError('unsafe_state_path')
    directories = [HOME, *(HOME / parent for parent in reversed(path.relative_to(HOME).parents)
                            if parent != Path('.'))]
    if path != HOME:
        directories.append(path)
    for directory in directories:
        if create:
            directory.mkdir(parents=directory == HOME, exist_ok=True, mode=0o700)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise BridgeError('unsafe_state_path')
    return path


def prepare():
    private_directory(STATE, create=True)
    for directory in (HOME, STATE):
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fchmod(fd, 0o700)
        finally:
            os.close(fd)


def atomic_bytes(path, data):
    private_directory(path.parent)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix='.' + path.name + '-')
    try:
        with os.fdopen(fd, 'wb') as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def atomic_json(path, obj):
    atomic_bytes(path, json.dumps(obj, ensure_ascii=False).encode('utf-8'))


def read_json(path):
    return load_json(path) or None


def signal_stop(path):
    private_directory(path.parent)
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW, 0o600)
    os.close(fd)


def alive(pid):
    if type(pid) is not int or pid<=1:return False
    try:os.kill(pid,0);return True
    except ProcessLookupError:return False
    except PermissionError:return True

@contextlib.contextmanager
def lock():
    prepare()
    fd = os.open(LOCK, os.O_CREAT | os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'a+b') as h:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise BridgeError('unsafe_state_path')
        os.fchmod(fd, 0o600)
        fcntl.flock(h.fileno(),fcntl.LOCK_EX)
        try:yield
        finally:fcntl.flock(h.fileno(),fcntl.LOCK_UN)

def get_current(clean=True):
    data=read_json(CURRENT)
    if not data:return None
    if not SESSION_ID.fullmatch(str(data.get('session',''))):
        if clean:CURRENT.unlink(missing_ok=True)
        return None
    folder = STATE / data['session']
    if folder.exists() or folder.is_symlink():
        private_directory(folder)
    if alive(data.get('pid')) and worker_matches(data['pid'], RUNTIME, folder):
        return data
    if clean:
        # Stale process URLs must never outlive the session as readable files.
        folder=STATE/str(data.get('session',''))
        if not folder.is_symlink() and ((read_json(folder/'ready.json') or {}).get('presentation')
                in ('native_track','indexed_track') or (folder/'indexed-status.json').is_file()):
            for candidate in folder.glob('window-*'):
                if re.fullmatch(r'window-[0-9]+\.(mkv|edl)',candidate.name):
                    with contextlib.suppress(OSError):candidate.unlink(missing_ok=True)
            for name in ('window-input.ts','window-output.mkv','window-output.edl'):
                with contextlib.suppress(OSError):(folder/name).unlink(missing_ok=True)
            for candidate in folder.glob('media-*'):
                if re.fullmatch(r'media-[a-z0-9_]{8}',candidate.name) and not candidate.is_symlink():
                    shutil.rmtree(candidate,ignore_errors=True)
            with contextlib.suppress(OSError):
                remove_session_cursor(folder/'ready.json', native_cursor(data['session']))
        with contextlib.suppress(OSError):(folder/'ready.json').unlink(missing_ok=True)
        CURRENT.unlink(missing_ok=True)
    return None

def find_python():
    for p in ('/opt/homebrew/bin/python3','/usr/local/bin/python3','/usr/bin/python3'):
        if Path(p).is_file():return p
    which=shutil.which('python3')
    if which:return which
    raise BridgeError('python_missing')

# The only message that leaves this private helper is a categorized, redacted
# diagnostic. Never send local source paths, tokenized HLS URLs or raw tracebacks
# to the IINA WebView, measurement reports, build history or terminal output.
FAILURE_REASONS = {
 'vsscript_python_config': 'VapourSynth가 Python 실행 파일 또는 라이브러리를 찾지 못했습니다.',
 'loopback_unavailable': '보조 엔진이 Mac의 127.0.0.1 로컬 포트를 열지 못했습니다.',
 'unsupported_tracks': '영상 트랙 하나와 정사각형 픽셀이 필요합니다. 회전이 지정된 영상은 원본으로 재생합니다.',
 'unsupported_fps': '45fps 미만 영상을 지원합니다.',
 'unsupported_codec': 'H.264, HEVC 또는 지원 조건의 AV1 영상이 필요합니다.',
 'unsupported_pixel_format': '지원하지 않는 비트 심도, 픽셀 형식 또는 색 범위입니다.',
 'unsupported_hdr': '지원하지 않는 HDR 형식은 원본으로 재생합니다.',
 'unsupported_performance': '60fps 보간 생성이 재생 속도를 따라가지 못해 원본으로 재생합니다.',
 'unsupported_resolution': '원본의 픽셀 수 또는 영상 크기가 지원 범위를 벗어났습니다.',
 'missing_audio': '보간에 사용할 내장 음성 트랙이 없습니다.',
 'audio_selection_unavailable': '선택한 내장 음성 트랙을 확인할 수 없습니다.',
 'unsupported_duration': '2초 이상 12시간 이하의 원본만 보간할 수 있습니다.',
 'unsupported_cadence': '영상의 프레임 간격이 일정한지 확인할 수 없어 원본을 유지합니다.',
 'timeline_analysis_required': '영상의 프레임 시간을 확인하지 못해 원본을 유지합니다.',
 'timeline_invalid_pts': '디코딩된 프레임 시간이 중복되거나 잘못되어 원본을 유지합니다.',
 'timeline_missing_coverage': '보간에 필요한 앞뒤 프레임을 찾지 못해 원본을 유지합니다.',
 'timeline_unsafe_gap': '프레임 간격이 너무 긴 구간은 원본으로 재생합니다.',
 'timeline_resource_limit': '영상 조각의 메모리 한도에 도달해 원본을 유지합니다.',
 'unsupported_position': '보간할 수 있는 위치로 조금 앞쪽으로 이동해 주세요.',
 'missing_executable': 'ffmpeg·ffprobe·vspipe 실행 환경을 확인해 주세요.',
 'source_probe': '원본의 코덱·컨테이너 정보를 읽지 못했습니다. NAS 접근 및 ffprobe를 확인해 주세요.',
 'unsupported_media': '현재 보간 엔진의 영상 코덱·해상도·오디오 조건을 충족하지 못했습니다.',
 'short_media': '5분 미만 영상이라 미리보기를 준비할 수 없습니다.',
 'source_access': '보조 실행기에서 원본에 접근하지 못했습니다. NAS 볼륨 및 파일 접근 권한을 확인해 주세요.',
 'python_dependency': 'Python 패키지 또는 실행 환경이 부족합니다. 기존 .command와 브리지의 Python 경로를 비교해 주세요.',
 'ffms2_plugin': 'FFMS2·VapourSynth 플러그인 초기화가 실패했습니다. 설치/로드 경로를 확인해 주세요.',
 'mvtools_encoding': 'MVTools·vspipe 영상 생성 단계가 실패했습니다. 개인 실행 로그를 확인해 주세요.',
 'audio_encoding': 'AAC 오디오 준비가 실패했습니다. ffmpeg 입력/디코딩을 확인해 주세요.',
 'video_stream': '생성된 영상 조각 검증이 실패했습니다. 원본 및 인코더 로그를 확인해 주세요.',
 'permission': '보조 실행기에 필요한 파일 또는 임시 디렉터리 접근이 거부됐습니다.',
 'backend_runtime': '보조 엔진이 준비 전에 종료됐습니다. 추가 로그 판독이 필요합니다.',
 'video_first_segment': '첫 2초 영상 조각 생성이 실패했습니다. 세부 오류 범주를 확인해 주세요.',
 'video_http_response': '첫 영상 조각을 HTTP로 제공하지 못했습니다. 앞선 인코더 오류가 있었는지 확인해 주세요.',
 'native_library': '네이티브 라이브러리 로딩 또는 아키텍처 호환 문제가 감지됐습니다.',
 'memory_pressure': '보조 엔진에서 메모리 부족 관련 오류가 감지됐습니다.',
 'vspipe_script_error': 'VSPipe 스크립트 평가 실패. 안전한 사전검사 결과를 확인해 주세요.',
 'synthetic_ffmpeg': '브리지 전용 합성 입력 생성에 실패했습니다.',
 'vspipe_short_output': 'VSPipe가 정상 종료했지만 출력이 부족합니다.',
 'preflight_timeout': '브리지 사전검사가 제한 시간을 넘겼습니다.',
 'preflight_io': '브리지 사전검사의 임시 파일 또는 실행 경로 오류입니다.',
}

def classify_backend_log(log_path):
    """Read ONLY the last 128 KiB of a private run log; return fixed whitelist labels.

    A late HTTP 503 traceback often hides the preceding '[오류] 구간 #0'
    FFmpeg/VSPipe failure. Scan both rather than truncating at the final traceback.
    No traceback, source path, token, arbitrary stderr, or log text leaves here.
    """
    try:
        with open(log_path,'rb') as h:
            h.seek(0,2)
            h.seek(max(0,h.tell()-131072))
            content=h.read(131072).decode('utf-8','replace').lower()
    except OSError:
        content=''
    last_tb=content.rfind('traceback (most recent call last)')
    traceback_text=content[last_tb:] if last_tb>=0 else content[-4000:]
    segment_failures=list(re.finditer(r'(?m)^\[오류\]\s*구간\s*#(\d+)\s*[^\n]*',content))
    last_segment=segment_failures[-1] if segment_failures else None
    segment_line=last_segment.group(0) if last_segment else ''
    # Prefer explicit in-segment error over the final secondary HTTP error.
    relevant=segment_line+'\n'+traceback_text
    tests=[
      ('vsscript_python_config',('failed to initialize vsscript','python executable and library path')),
      ('loopback_unavailable',('bridge_loopback_unavailable',)),
      ('unsupported_tracks',('bridge_unsupported_tracks',)),
      ('unsupported_fps',('bridge_unsupported_fps',)),
      ('unsupported_codec',('bridge_unsupported_codec',)),
      ('unsupported_pixel_format',('bridge_unsupported_pixel_format',)),
      ('unsupported_hdr',('bridge_unsupported_hdr',)),
      ('unsupported_performance',('unsupported_performance',)),
      ('unsupported_resolution',('bridge_unsupported_resolution',)),
      ('missing_audio',('bridge_missing_audio',)),
      ('audio_selection_unavailable',('bridge_audio_selection_unavailable',)),
      ('unsupported_duration',('bridge_unsupported_duration',)),
      ('unsupported_cadence',('bridge_unsupported_cadence',)),
      ('timeline_analysis_required',('timeline_analysis_required',)),
      ('timeline_invalid_pts',('timeline_invalid_pts',)),
      ('timeline_missing_coverage',('timeline_missing_coverage',)),
      ('timeline_unsafe_gap',('timeline_unsafe_gap',)),
      ('timeline_resource_limit',('timeline_resource_limit',)),
      ('unsupported_position',('bridge_unsupported_position',)),
      ('source_access',('원본 파일을 열 수 없습니다','source_file_unavailable','no such file or directory','no such file')),
      ('permission',('permissionerror','permission denied','operation not permitted','접근이 거부','errno 13')),
      ('short_media',('5분 이상 길이의 영상',)),
      ('unsupported_media',('h.264 8-bit sdr','1080p 이상 원본','45fps 미만','오디오가 필요')),
      ('source_probe',('원본 분석 실패','비디오 트랙을 찾을 수 없습니다','invalid data found when processing input')),
      ('python_dependency',('modulenotfounderror','no module named','importerror','cannot import name')),
      ('ffms2_plugin',('no attribute ffms2','libffms2','ffms2.source','failed to load plugin','plugin not found')),
      ('mvtools_encoding',('no attribute mv.','no attribute mvtools','mvtools error','mvtools failed','vspipe 실패',
                           'vapoursynth error','vspipe=','mvtools frame shortage','vpy script')),
      ('missing_executable',('ffmpeg / ffprobe / vspipe 설치','vspipe: command not found','ffmpeg: command not found')),
      ('audio_encoding',('[audio b error]','aac encoding failed','audio encode failed','오디오 인코딩 실패')),
      ('video_stream',('첫 a/v 타임스탬프 불일치','invalid mpeg-ts','non-monotonous dts')),
    ]
    code='backend_runtime'
    if last_segment and 'vspipe=' in segment_line:
        inner=segment_line.split('ffmpeg=',1)[-1].split(':',1)[-1] if 'ffmpeg=' in segment_line else segment_line
        specific=categorize_vspipe(inner)
        if specific!='vspipe_script_error':code=specific
    for label,terms in ([] if code!='backend_runtime' else tests):
        if any(t in relevant for t in terms):
            code=label;break
    if code=='backend_runtime' and segment_failures:
        code='video_first_segment'
    elif code=='backend_runtime' and ('http error 503' in relevant or 'video segment unavailable' in relevant):
        code='video_http_response'
    stage='process_launch'
    for token,phase in [('[2u video]','checking_source'),('[2u source fps]','source_analyzed'),
       ('[audio b ok]','audio_prepared'),('[mvtools]','video_prepared'),('[2u startup]','hls_prepared')]:
        if token in content:stage=phase
    if last_segment is not None and stage=='audio_prepared':
        stage='first_video_segment_failed' if int(last_segment.group(1))==0 else 'video_segment_failed'
    evidence=[]
    # Only fixed vocabulary and small numerical exit codes, never raw log content.
    if '[audio b ok]' in content:evidence.append('continuous_aac_prepared')
    if segment_failures:evidence.append('video_segment_error_logged')
    if re.search(r'http error 503|video segment unavailable',content):evidence.append('http_video_unavailable')
    if 'traceback (most recent call last)' in content:evidence.append('python_traceback')
    if '[mvtools]' in content:evidence.append('mvtools_success_seen')
    result={'code':code,'stage':stage,'message':FAILURE_REASONS[code],
            'evidence':evidence,'from_previous_run':True}
    if last_segment is not None:
        result['segment_index']=min(99999,int(last_segment.group(1)))
        for label,pattern in (('vspipe_exit_code',r'vspipe=(-?\d+)'),('ffmpeg_exit_code',r'ffmpeg=(-?\d+)')):
            m=re.search(pattern,segment_line)
            if m and -255<=int(m.group(1))<=255:result[label]=int(m.group(1))
    return result

def recover_prior_failure():
    """Read the LAST private session from old 2U/2V runs, without replaying it.

    Older bridge versions exited with a generic error and retained execution.log
    in user-private sessions. Do not scan arbitrary directories or expose content.
    """
    try:
        candidates=[]
        for session in STATE.iterdir():
            if session.is_symlink() or not session.is_dir() or not re.fullmatch(r'[0-9a-f]{24}',session.name):continue
            p=session/'execution.log'
            if p.is_file() and not p.is_symlink():
                candidates.append((p.stat().st_mtime,p))
        if not candidates:return None
        log=max(candidates,key=lambda x:x[0])[1]
        with open(log,'rb') as h:
            h.seek(0,2);h.seek(max(0,h.tell()-32_000))
            tail=h.read(32_000).decode('utf-8','replace').lower()
        # A completed old session isn't evidence of a startup failure.
        if '[2u startup]' in tail or not any(mark in tail for mark in (
                '[오류]', 'traceback (most recent call last)', 'conversion failed',
                'failed to initialize', 'killed:')):
            return None
        failure=classify_backend_log(log)
        failure['recovered_from_previous_private_log']=True
        return failure
    except OSError:return None

def last_failure():
    info=read_json(LAST_FAILURE)
    if not info:
        info=recover_prior_failure()
        if info:
            # Save only the redacted category for subsequent IINA status reads.
            save_failure(info)
    if not info or info.get('code') not in FAILURE_REASONS:return None
    return {'code':info['code'],'stage':str(info.get('stage','unknown'))[:40],
            'message':FAILURE_REASONS[info['code']],
            'from_previous_run':bool(info.get('recovered_from_previous_private_log'))}

def save_failure(info):
    atomic_json(LAST_FAILURE,{'code':info['code'],'stage':info['stage'],
      'recorded_at_unix':int(time.time()),
      'recovered_from_previous_private_log':bool(info.get('recovered_from_previous_private_log'))})

def diagnose():
    # Truly read-only: no lock(), prepare(), write, process start, or cleanup.
    # Re-read the latest private log even when last_failure.json caches the old
    # generic backend_runtime categorization. This repairs earlier misdiagnosis.
    cached=read_json(LAST_FAILURE)
    detail=recover_prior_failure()
    status_data=get_current(clean=False)
    if detail:
        # If a successful later session exists, never report an old failure as current.
        data={k:detail[k] for k in ('code','stage','message','evidence',
             'segment_index','vspipe_exit_code','ffmpeg_exit_code') if k in detail}
        data['from_previous_run']=True
    elif cached and cached.get('code') in FAILURE_REASONS:
        data={'code':cached['code'],'stage':str(cached.get('stage','unknown'))[:40],
              'message':FAILURE_REASONS[cached['code']],
              'evidence':['saved_failure_category_only'],
              'from_previous_run':bool(cached.get('recovered_from_previous_private_log'))}
    else:data=None
    checks={}
    for item in ('ffmpeg','ffprobe','vspipe','python3'):
        checks[item+'_found']=bool(shutil.which(item) or any(Path(prefix+'/'+item).is_file()
            for prefix in ('/opt/homebrew/bin','/usr/local/bin','/usr/bin')))
    checks['ffms2_plugin_candidate_present']=any(
        x.is_file() for parent in ('/opt/homebrew/opt/ffms2','/usr/local/opt/ffms2')
        for x in Path(parent).glob('lib/python*/site-packages/vapoursynth/plugins/libffms2.dylib'))
    emit(ok=True,installed=CODE.is_file(),last_failure=data,
         status='running' if status_data else 'not_running',
         runtime_checks=checks,
         note='기존 비공개 로그 소급 판독만 수행. 영상 재실행·파일 수정 없음. 명시된 범주와 종료 코드 외 원문·경로·토큰을 출력하지 않음.')

def cached_preflight(folder):
    cache = HOME / 'runtime-check'
    private_directory(cache, create=True)
    env = runtime_environment(folder / 'vs-config')
    fingerprint = runtime_fingerprint(env, RUNTIME)
    stamp = read_json(cache / 'verified.json') or {}
    template = cache / 'vapoursynth.toml'
    config = folder / 'vs-config' / 'vapoursynth' / 'vapoursynth.toml'
    if fingerprint and fingerprint == stamp.get('fingerprint') and not template.is_symlink() and template.is_file():
        try:
            data = template.read_bytes()
            if sha256(data).hexdigest() == stamp.get('config_sha256'):
                config.parent.mkdir(mode=0o700)
                config.write_bytes(data)
                return env, {'ok': True}, True
        except OSError:
            pass
    (cache / 'verified.json').unlink(missing_ok=True)
    result = check_environment(env, work_dir=folder)
    if result['ok'] and fingerprint and config.is_file() and fingerprint == runtime_fingerprint(env, RUNTIME):
        data = config.read_bytes()
        atomic_bytes(template, data)
        atomic_json(cache / 'verified.json', {'fingerprint': fingerprint,
                                            'config_sha256':sha256(data).hexdigest()})
    return env, result, False


def native_cursor(session):
    return Installation(Path.home()).plugins/'.data'/PLUGIN_IDS[0]/f'motion-cursor-{session}.json'


def start(source, session, position, audio_stream_index=None, adaptive=False, original_first=False, smooth=False,
          indexed=False, high_performance=False):
    if not CODE.is_file() or CODE.is_symlink():raise BridgeError('bridge_not_installed')
    private_directory(RUNTIME)
    if not session or not SESSION_ID.fullmatch(session):raise BridgeError('invalid_session')
    if not math.isfinite(position) or not 0 <= position < 43200:
        raise BridgeError('unsupported_position')
    src=Path(source).expanduser()
    if not src.is_absolute() or not src.is_file():raise BridgeError('source_file_unavailable')
    if src.suffix.lower() not in ('.mp4','.mkv','.mov','.m4v','.ts','.webm'):
        raise BridgeError('unsupported_file_extension')
    with lock():
        if get_current():raise BridgeError('another_session_running')
        folder=STATE/session
        folder.mkdir(mode=0o700)
        atomic_json(folder/'progress.json', {'stage':'engine'})
        begin=time.monotonic()
        env,pre,preflight_cached=cached_preflight(folder)
        preflight_s=round(time.monotonic()-begin,4)
        if not pre['ok']:
            shutil.rmtree(folder/'vs-config',ignore_errors=True)
            save_failure(pre)
            raise BridgeError('bridge_runtime_preflight_failed:'+pre['code'])
        ready=folder/'ready.json';stop_file=folder/'stop.signal';output=folder/'results'
        cmd=[find_python(),'-I','-u','-c',
             # An isolated Python ignores ambient PYTHONPATH. Add only its installed runtime.
             'import runpy,sys; script=sys.argv.pop(1); sys.path.insert(0,sys.argv.pop(1)); runpy.run_path(script,run_name="__main__")',
             str(CODE),str(RUNTIME),'--input',str(src),'--start-at',str(position),
             '--video-segment-seconds','2','--seek-lane-policy','dynamic',
             '--warm-next','off','--no-open','--bridge-ready-file',str(ready),
             '--bridge-stop-file',str(stop_file),'--bridge-max-wall-s','86400',
             '--output-dir',str(output)]
        cmd.extend(['--source-cadence-cache',str(HOME/'source-cadence.json')])
        if adaptive:
            cmd.append('--adaptive-fps')
        if original_first:
            if not Installation(Path.home()).parents_safe(native_cursor(session)):
                raise BridgeError('unsafe_state_path')
            from resource_budget import ResourceBudget
            resources = ResourceBudget.for_host(os.environ.get('IINA_MOTION_RESOURCE_POLICY','auto'),
                                                'high' if high_performance else 'normal')
            cmd = ['/usr/bin/nice','-n',str(resources.worker_nice()),*cmd,'--original-first','--native-cursor',
                   str(native_cursor(session))]
            if smooth:
                cmd.append('--smooth-playback')
            else:
                cmd.append('--indexed-vfr')
            if indexed:
                cmd.append('--indexed-video')
            if high_performance:
                cmd.append('--high-performance')
        if audio_stream_index is not None:
            cmd.extend(('--audio-stream-index',str(audio_stream_index)))
        log=folder/'execution.log'
        with log.open('xb') as h:
            proc=subprocess.Popen(cmd,cwd=str(RUNTIME),stdin=subprocess.DEVNULL,
                    stdout=h,stderr=subprocess.STDOUT,start_new_session=True,close_fds=True,env=env)
        atomic_json(CURRENT,{'session':session,'pid':proc.pid})
        LAST_FAILURE.unlink(missing_ok=True)
    deadline=time.monotonic()+125
    while time.monotonic()<deadline:
        if stop_file.is_file():
            emit(ok=True,status='cancelled',version=VERSION,session=session)
            return
        data=read_json(ready)
        if data and data.get('ready') and data.get('pid')==proc.pid:
            if data.get('version')!=VERSION:
                signal_stop(stop_file)
                raise BridgeError('bridge_version_mismatch')
            emit(ok=True,status='ready',version=VERSION,session=session,url=data.get('url'),
                 duration_s=data['duration_s'],output_fps=60,media=read_json(folder/'source-info.json'),
                 source_duration_s=data.get('source_duration_s'),
                 presentation=data.get('presentation'),
                 prepared=data.get('prepared'),entry_manifest=data.get('entry_manifest') is True,
                 adaptive=data.get('adaptive') is True,
                 timing={**data.get('timing',{}),'preflight_s':preflight_s,'preflight_cached':preflight_cached})
            return
        if proc.poll() is not None:
            shutil.rmtree(folder/'vs-config',ignore_errors=True)
            if proc.returncode==0:
                emit(ok=True,status='cancelled',version=VERSION,session=session)
                return
            with lock():
                if (read_json(CURRENT) or {}).get('session')==session:
                    failure=classify_backend_log(log)
                    if failure['code'] in ('vsscript_python_config','python_dependency','ffms2_plugin',
                                           'native_library','mvtools_encoding','vspipe_script_error'):
                        (private_directory(HOME/'runtime-check')/'verified.json').unlink(missing_ok=True)
                    save_failure(failure)
                    CURRENT.unlink(missing_ok=True)
                else:
                    failure=classify_backend_log(log)
            raise BridgeError('backend_initialization_failed:'+failure['code'],read_json(folder/'source-info.json'))
        time.sleep(.1)
    signal_stop(stop_file)
    raise BridgeError('backend_startup_timeout_requested_stop')


def stop(session=None):
    with lock():
        data=get_current()
        if not data or (session is not None and data['session']!=session):
            emit(ok=True,status='already_stopped',version=VERSION)
            return
        folder=STATE/data['session']
        signal_stop(folder/'stop.signal')
        emit(ok=True,status='stop_requested',version=VERSION,session=data['session'])


def status():
    with lock():
        data=get_current()
        if not data:
            emit(ok=True,status='not_running',version=VERSION,revision=REVISION,engine_display_version=ENGINE_DISPLAY_VERSION,installed=CODE.is_file(),
                 indexed_video=True,last_failure=last_failure())
            return
        folder=STATE/data['session']
        phase='stopping' if (folder/'stop.signal').is_file() else 'running' if (folder/'ready.json').is_file() else 'starting'
        emit(ok=True,status=phase,version=VERSION,revision=REVISION,engine_display_version=ENGINE_DISPLAY_VERSION,session=data['session'],
             installed=CODE.is_file(),indexed_video=True,last_failure=None)


def standalone_preflight():
    with tempfile.TemporaryDirectory(prefix='motion-bridge-check-') as work:
        root=Path(work)
        result=check_environment(runtime_environment(root/'vs-config'),work_dir=root,check_encoders=True)
        emit(**result,version=VERSION,revision=REVISION)
        return 0 if result['ok'] else 3


def export_report(folder, session, client):
    if session and not SESSION_ID.fullmatch(session):
        raise ReportError('invalid_session','input')
    if not folder:
        raise ReportError('report_destination','destination')
    try:
        if len(client)>65_536:
            raise ValueError('report payload too large')
        payload=json.loads(client)
        if not isinstance(payload,dict):
            raise ValueError('invalid payload')
    except (ValueError, RecursionError) as error:
        raise ReportError('invalid_report_data','input') from error
    engine={}
    media={}
    try:
        if session:
            base=STATE/session
            if not HOME.is_symlink() and not STATE.is_symlink() and base.is_dir() and not base.is_symlink():
                media=load_json(base/'source-info.json')
                engine=active_snapshot(base/'ready.json')
                if window_status := load_json(base/'window-status.json'):
                    engine={'native_track':window_status.get('counts'),
                            'native_events':window_status.get('events'),
                            'resource_budget':window_status.get('resource_budget')}
                elif indexed := (load_json(base/'indexed-result.json') or load_json(base/'indexed-status.json')):
                    engine={'indexed_track':indexed,'resource_budget':indexed.get('resource_budget')}
                elif not engine and not (base/'results').is_symlink():
                    engine=load_json(base/'results'/'2U_측정결과.json')
        failure={} if payload.get('phase')=='playing' and not payload.get('error') else last_failure() or {}
        document=report_document(payload,media,engine,dependencies(),REVISION,VERSION,failure,
                                 set(FAILURE_REASONS),ENGINE_DISPLAY_VERSION)
    except (OSError, ValueError, TypeError) as error:
        raise ReportError('report_collect_failed','collect') from error
    file=write_zip(Path(folder),document)
    emit(ok=True,version=VERSION,path=str(file))


def main():
    parser=argparse.ArgumentParser(description='IINA-Motion opt-in bridge; use with IINA plugin only.')
    parser.add_argument('command',choices=('start','stop','status','diagnose','preflight','report'))
    parser.add_argument('--source')
    parser.add_argument('--session')
    parser.add_argument('--position',type=float,default=0)
    parser.add_argument('--audio-stream-index',type=int)
    parser.add_argument('--adaptive-fps',action='store_true')
    parser.add_argument('--original-first',action='store_true')
    parser.add_argument('--smooth-playback',action='store_true')
    parser.add_argument('--indexed-video',action='store_true')
    parser.add_argument('--high-performance',action='store_true')
    parser.add_argument('--folder')
    parser.add_argument('--client',default='{}')
    a=parser.parse_args()
    os.umask(0o077)
    try:
        if a.command=='start':
            if not a.source:raise BridgeError('source_required')
            if a.smooth_playback and not a.original_first:
                raise BridgeError('bridge_response_invalid')
            if a.indexed_video and (not a.original_first or not a.smooth_playback or a.adaptive_fps):
                raise BridgeError('bridge_response_invalid')
            if a.high_performance and (not a.original_first or a.smooth_playback or a.adaptive_fps):
                raise BridgeError('bridge_response_invalid')
            start(a.source,a.session,a.position,a.audio_stream_index,a.adaptive_fps,a.original_first,
                  a.smooth_playback,a.indexed_video,a.high_performance)
        elif a.command=='stop':stop(a.session)
        elif a.command=='diagnose':diagnose()
        elif a.command=='preflight':
            return standalone_preflight()
        elif a.command=='report':
            export_report(a.folder,a.session,a.client)
        else:status()
        return 0
    except ReportError as e:
        emit(ok=False,error=str(e),stage=e.stage);return 2
    except BridgeError as e:
        emit(ok=False,error=str(e),media=e.media);return 2
    except Exception as e:
        # Do not expose source paths, command arguments or local URLs in stdout.
        emit(ok=False,error='unexpected_'+type(e).__name__);return 1

if __name__=='__main__':sys.exit(main())
