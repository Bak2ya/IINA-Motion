#!/usr/bin/env python3
"""IINA Motion 2H: no-duplicate, immediate-retryable far-prefetch gate probe.

Experimental and intentionally conservative, NOT a production fix:
 * A near/seeked video segment is encoded only with actual MVTools (no fake 60fps).
 * Distant speculative video GET returns HTTP 503 + Retry-After: 1 immediately;
   no held HTTP connection, no speculative duplicate bytes retained by IINA.
 * IINA may treat 503 as fatal instead of retrying; this is exactly what 2H tests.
 * Before playhead handshake only initial 12s are eligible for video encoding.
 * Existing read-only IINA v0.2.0 telemetry plugin, single-pass AAC, no source/IINA edits.
 * 2H smoke can verify server behavior, NOT actual IINA retry/seek/picture quality.
"""
from __future__ import annotations
import argparse
from collections import Counter, deque
import re
import urllib.parse
import contextlib
import http.server
import json
import math
import os
from pathlib import Path
import platform
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

from experiment2e_playhead import Handler2E, Telemetry
from experiment2d_r33 import SinglePassAudio
from experiment2d_r3 import (
    SegmentEngine, analyze, check_stream, choose, ffms_env, found,
    get_stream_start, make_master, stamp,
)

class AdaptiveTelemetry(Telemetry):
    def latest(self):
        with self.lock:
            s = self.samples[-1].copy() if self.samples else None
        if s is None:
            return None
        age = time.monotonic() - self.engine.started - s['at_s']
        # Telemetry timestamps are rounded to milliseconds; allow tiny negative
        # differences caused by rounding, never treat a fresh report as stale.
        if age < -0.05 or age > 3.0:
            return None
        s['age_s'] = round(max(0.0,age), 3)
        return s

class AdaptiveEngine(SegmentEngine):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.telemetry = None
        self.adaptive_decisions = deque(maxlen=3000)
        self.decision_counts = Counter()
        self.prefetch_fast_indices = set()
        self.near_indices = set()
        self.telemetry_missing_indices = set()
        self.jump_prewarm_attempts = 0
        self.jump_prewarm_successes = 0
        self.jump_prewarm_failures = []
        self.prewarm_lock = threading.Lock()
        self.prewarm_inflight = set()
        self.max_prewarm = 7

    def preferred_mode(self, index):
        # No gating, no pending HTTP request held for a future position.
        sample = self.telemetry.latest() if self.telemetry else None
        target_t = 4*index
        if sample is None:
            mode=('mvtools' if index<=2 else 'fast_seek_duplicate')
            reason=('initial_safe_window' if index<=2 else 'telemetry_missing_fast_failsafe')
            rel = None
        else:
            rel=target_t-float(sample['position_s'])
            # +24s is baseline far-ahead criterion, protect a wider nearby band
            # incl. preceding ~12s for seek preroll. Advance through it with MVTools.
            if -12 <= rel <= 24:
                mode='mvtools'
                reason='live_playhead_neighborhood'
            else:
                mode='fast_seek_duplicate'
                reason=('ahead_speculative' if rel>24 else 'behind_playhead')
        with self.guard:
            self.decision_counts[reason]+=1
            if reason=='ahead_speculative': self.prefetch_fast_indices.add(index)
            if reason=='live_playhead_neighborhood': self.near_indices.add(index)
            if sample is None: self.telemetry_missing_indices.add(index)
            self.adaptive_decisions.append({
                'at_s':round(time.monotonic()-self.started,3),
                'segment':index,
                'segment_start_s':target_t,
                'playhead_s':round(sample['position_s'],3) if sample else None,
                'telemetry_age_s':sample['age_s'] if sample else None,
                'ahead_s':round(rel,2) if rel is not None else None,
                'decision':mode,
                'reason':reason,
            })
        return mode

    def prewarm_seek(self, position):
        index = max(0,min(self.count-1,int(position//4)))
        with self.prewarm_lock:
            if index in self.prewarm_inflight or self.jump_prewarm_attempts>=self.max_prewarm:
                return
            self.prewarm_inflight.add(index)
            self.jump_prewarm_attempts+=1
        def worker():
            try:
                # This is a best-effort async priority hint. It NEVER stalls
                # telemetry POST or HTTP segment requests.
                p=self.process_segment(index,source='jump_prewarm')
                with self.prewarm_lock:self.jump_prewarm_successes+=1
                print(f'[2F SEEK PREWARM] 구간 #{index} 준비 완료',flush=True)
            except Exception as e:
                with self.prewarm_lock:self.jump_prewarm_failures.append(str(e)[:200])
                print(f'[2F SEEK PREWARM] 구간 #{index} 생성 실패: {e}',flush=True)
            finally:
                with self.prewarm_lock:self.prewarm_inflight.discard(index)
        threading.Thread(target=worker,daemon=True,name=f'2F-seek-{index}').start()

    def snapshot(self):
        out=super().snapshot()
        with self.guard:
            out['adaptive']={
                'decision_counts':dict(self.decision_counts),
                'ahead_speculative_unique':len(self.prefetch_fast_indices),
                'live_near_unique':len(self.near_indices),
                'missing_telemetry_unique':len(self.telemetry_missing_indices),
                'decision_tail':list(self.adaptive_decisions)[-80:],
                'rule':'fresh telemetry <= 3s; MVTools for -12 to +24s; fast 60fps duplicate otherwise; missing telemetry: MVTools only first 12s, fast duplicates elsewhere, stop test after 12s no handshake',
                'risk':'IINA may retain speculative duplicate frames already downloaded; server-side upgrade cannot replace those frames in client cache',
            }
        with self.prewarm_lock:
            out['adaptive']['jump_prewarm']={
                'attempted':self.jump_prewarm_attempts,
                'successes':self.jump_prewarm_successes,
                'failures':list(self.jump_prewarm_failures),
            }
        return out

class AdaptiveTelemetryWithPrewarm(AdaptiveTelemetry):
    def push(self, position, paused, jump, kind):
        sample=super().push(position,paused,jump,kind)
        if sample['jump']:
            self.engine.prewarm_seek(position)
        return sample



class GateEngine(AdaptiveEngine):
    """Keep the source encoder unchanged, but NEVER generate duplicate output."""
    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        self.gate_lock=threading.Lock()
        self.gate_events=deque(maxlen=1600)
        self.gate_counts=Counter()
        self.gate_denied_indices=set()
        self.gate_allowed_indices=set()
        self.gate_promoted_indices=set()
        self.gate_first_denied=None
        self.gate_warned=False

    def preferred_mode(self,index):
        # The only permissible real-video mode in 2H.
        return 'mvtools'

    def gate_video_get(self,index):
        sample=self.telemetry.latest() if self.telemetry else None
        at=round(time.monotonic()-self.started,3)
        target=index*4
        distance=(target-float(sample['position_s'])) if sample else None
        # First three 4s segments allowed only for opening handshake.
        # All other video GETs need FRESH reported playback position.
        # A previously generated true-MVTools file is always safe to serve.
        # This avoids unnecessary 503 for seeking/backfill; no duplicate bytes.
        with self.guard:
            cached_real=(self.segment_modes.get(index)=='mvtools' and
                         (self.root/f'seg_{index:05d}.ts').is_file())
        if cached_real:
            allowed=True;reason='cached_mvtools'
        elif sample is None:
            allowed=index<=2
            reason='bootstrap' if allowed else 'no_fresh_playhead'
        elif -12<=distance<=24:
            allowed=True;reason='near_playhead'
        else:
            allowed=False
            reason='far_ahead' if distance>24 else 'far_behind'
        with self.gate_lock:
            prior=index in self.gate_denied_indices
            self.gate_counts['allowed' if allowed else 'denied']+=1
            self.gate_counts[reason]+=1
            if allowed:
                self.gate_allowed_indices.add(index)
                if prior:self.gate_promoted_indices.add(index)
            else:
                self.gate_denied_indices.add(index)
                if self.gate_first_denied is None:self.gate_first_denied=index
            self.gate_events.append({
                'at_s':at,'segment':index,'playhead_s':sample['position_s'] if sample else None,
                'telemetry_age_s':sample['age_s'] if sample else None,
                'ahead_s':round(distance,2) if distance is not None else None,
                'allowed':allowed,'reason':reason,'http_code':200 if allowed else 503,
                'response_policy':'no_wait_retry_after_1' if not allowed else 'encode_mvtools_only'
            })
            denied=self.gate_counts['denied']
            if denied>=5 and not self.gate_warned:
                self.gate_warned=True
                print('[2H 주의] 먼 선행 요청에 503이 5회 이상 발생. IINA가 재시도하지 않으면 재생이 멈출 수 있습니다.',flush=True)
        if not allowed and denied<=3:
            rel_label=(f'{distance:.1f}s 앞' if distance is not None else '위치 보고 없음')
            print('[2H 먼 요청 503] #%d / %s / %s' % (index,rel_label,reason),flush=True)
        return allowed

    def snapshot(self):
        out=super().snapshot()
        with self.gate_lock:
            out['gate_2h']={
                'policy':'near playhead [-12,+24] or first three bootstrap segments: MVTools. Far requests: immediate 503 Retry-After 1, zero video bytes. No client-retry guarantee.',
                'counts':dict(self.gate_counts),
                'denied_unique':len(self.gate_denied_indices),
                'allowed_unique':len(self.gate_allowed_indices),
                'denied_then_allowed_unique':len(self.gate_promoted_indices),
                'denied_then_allowed_indices':sorted(self.gate_promoted_indices),
                'first_denied_interval_s':([4*self.gate_first_denied,4*(self.gate_first_denied+1)] if self.gate_first_denied is not None else None),
                'events_tail':list(self.gate_events)[-120:],
                'interpretation':'503 acceptance/retries must be checked on actual IINA. Server success is not a playback success.'
            }
        out['adaptive']['rule']='2H: HTTP rejects remote requests WITHOUT waiting; every generated real segment is MVTools. 2F prewarm on detected seek is kept.'
        out['adaptive']['risk']='IINA may abort HLS playback on HTTP 503; this experiment tests compatibility, NOT an established solution.'
        return out


class GateHandler(Handler2E):
    def do_GET(self):
        m=re.fullmatch(r'/seg_(\d{5})\.ts',urllib.parse.urlsplit(self.path).path)
        if m and int(m.group(1))<self.server.engine.count:
            if not self.server.engine.gate_video_get(int(m.group(1))):
                # Immediate, fully terminated response; never wait for playhead.
                self.send_response(503,'Speculative segment deferred')
                self.send_header('Retry-After','1')
                self.send_header('Cache-Control','no-store')
                self.send_header('Content-Length','0')
                self.end_headers()
                return
        return super().do_GET()


def test_around_seeks():
    print('\n▶ 2H 진단: 분홍색 F/복제 프레임은 더 이상 생성하지 않습니다.')
    print('① 처음 15~20초를 자연 재생. 화면 중단/로딩/오류가 있으면 즉시 관찰하세요.')
    print('② 가능하면 03:15로 탐색 → 10초 재생 → 00:30으로 복귀하세요.')
    print('③ 00:32/01:04 오디오, 탐색 속도, 영상 끊김, 팬 소음 변화를 확인하세요.')
    print('④ 재생이 중단되거나 오류가 발생하면 무리해서 반복하지 말고 Return을 누르세요.')
    print('   HTTP 503이 IINA에서 허용되는지 확인하는 *실험*입니다. 성공을 보장하지 않습니다.')
    print('   플러그인 패널은 없으며 기존 2F.1 Playhead Probe v0.2.0을 그대로 사용합니다.')
    try:input('▶ 모든 확인 후 Return 한 번: ')
    except EOFError: print('[2H] 비대화 시험')


def run(ns):
    ffmpeg,ffprobe,vspipe=(found(t) for t in ('ffmpeg','ffprobe','vspipe'))
    if not ffmpeg or not ffprobe or (not vspipe and not ns.mock_video):
        raise RuntimeError('ffmpeg / ffprobe / vspipe 설치가 필요합니다.')
    src=ns.input or (choose() if platform.system()=='Darwin' else None)
    if src is None:
        print('[2H] 파일 선택 취소');return 0
    if not src.is_file():raise RuntimeError('원본 파일을 열 수 없습니다.')
    duration, fps, meta, audio=analyze(ffprobe,src)
    if duration<ns.seconds:raise RuntimeError('5분 이상 길이의 영상이 필요합니다.')
    if not audio or not 0<fps<45:raise RuntimeError('45fps 미만 영상과 오디오가 필요합니다.')
    if not ns.mock_video:
        if meta.get('codec_name')!='h264' or '10' in str(meta.get('pix_fmt') or '') or meta.get('color_transfer') in ('smpte2084','arib-std-b67'):
            raise RuntimeError('이번 시험은 H.264 8-bit SDR 원본만 지원합니다.')
        if int(meta.get('width') or 0)<1920 or int(meta.get('height') or 0)<1080:
            raise RuntimeError('1080p 이상 원본만 지원합니다.')
    output=ns.output_dir or (Path(__file__).resolve().parent/'2H_결과')
    output.mkdir(parents=True,exist_ok=True)
    started=time.monotonic()
    report={
        'experiment':'2H','goal':'test immediate 503 Retry-After 1 for distant HLS prefetch while producing only true MVTools video near playhead',
        'input_path_saved':False,'token_saved':False,'stock_iina_modified':False,
        'duration_s':ns.seconds,'output_fps':60,'mock_video':bool(ns.mock_video),
        'actual_first_frame_latency_measured':False,
        'quality_warning':'HTTP 503 may be fatal in IINA HLS. This is compatibility probing, not a validated playback solution. No duplicate frames are generated in normal 2H mode.',
        'request_gating_used':True,'video_requests_blocked_on_playhead':False,
        'success_exit':False,'handshake_timeout':False,
    }
    token=secrets.token_hex(16)
    env=ffms_env()
    with tempfile.TemporaryDirectory(prefix='iina-motion-2h-') as temp:
        root=Path(temp)
        audio_manager=SinglePassAudio(src,root,ffmpeg,ffprobe,ns.seconds)
        engine=GateEngine(src,root,ffmpeg,ffprobe,vspipe,env,fps,0,ns.seconds,True,
            width=(min(320,int(meta.get('width') or 320)) if ns.mock_video else 1920),
            cache_mib=ns.cache_mib,budget=ns.budget,seek_strategy='fast',mock_video=ns.mock_video)
        telemetry=AdaptiveTelemetryWithPrewarm(engine)
        engine.telemetry=telemetry
        server=http.server.ThreadingHTTPServer(('127.0.0.1',0),GateHandler)
        server.daemon_threads=True
        server.engine=engine;server.has_audio=True;server.master=make_master(True)
        server.audio_manager=audio_manager;server.audio_playlist=audio_manager.playlist()
        server.audio_strategy='R3.2-B single continuous AAC encoder'
        server.telemetry=telemetry;server.telemetry_token=token
        th=threading.Thread(target=server.serve_forever,daemon=True);th.start()
        base=f'http://127.0.0.1:{server.server_address[1]}/'
        url=base+'master.m3u8?token='+token
        try:
            with urllib.request.urlopen(url,timeout=10) as u:
                assert b'#EXT-X-STREAM-INF' in u.read()
            with urllib.request.urlopen(base+'seg_00000.ts',timeout=135) as u:
                assert u.read(1)==b'\x47'
            with urllib.request.urlopen(base+'audio_00000.ts',timeout=10) as u:
                assert u.read(1)==b'\x47'
            vstream=check_stream(ffprobe,root/'seg_00000.ts',False)
            va=get_stream_start(ffprobe,root/'seg_00000.ts','v:0')
            aa=get_stream_start(ffprobe,root/'audio_00000.ts','a:0')
            if va is None or aa is None or abs(va-aa)>.065:
                raise RuntimeError('첫 A/V 타임스탬프 불일치')
            report['initial_prepare_s']=round(time.monotonic()-started,3)
            report['first_av_delta_s']=round(aa-va,5)
            print('[2H STARTUP] 인코딩+첫 영상 준비 %.2fs / A/V 시작 차이 %.5fs'%(
                report['initial_prepare_s'],report['first_av_delta_s']),flush=True)
            print('[2H] 기존 Motion 2F.1 Playhead Probe v0.2.0 그대로 사용 — 플러그인 재설치 불필요')
            print('[2H] 재생 위치 -12~+24초는 MVTools, 먼 선행 요청은 즉시 HTTP 503(재시도 안내). 복제 프레임 생성 금지.')
            print('[2H] 위치 통신 없으면 12초 후 안전 중단. IINA가 503을 재시도하는지 재생/탐색을 관찰')
            if ns.smoke:
                try:
                    urllib.request.urlopen(base+'motion2e?token=invalid&pos=12',timeout=5)
                    raise AssertionError('Unauthorized telemetry must fail')
                except urllib.error.HTTPError as e:
                    assert e.code==403
                def getseg(idx,code):
                    try:
                        with urllib.request.urlopen(base+f'seg_{idx:05d}.ts',timeout=80) as u:
                            assert code==200 and u.read(1)==b'\x47'
                    except urllib.error.HTTPError as e:
                        assert e.code==code, (e.code,code)
                        assert e.headers.get('Retry-After')=='1'
                        assert int(e.headers.get('Content-Length','-1'))==0
                def pos(value):
                    path=base+f'motion2e?token={token}&pos={value:.3f}&paused=0&kind=tick'
                    with urllib.request.urlopen(path,timeout=6) as u:assert u.status==200
                # Empty telemetry -> initial 0-12s only, far requests get 503.
                getseg(70,503)
                pos(6.0)
                getseg(70,503)
                getseg(2,200)
                pos(278.0)
                getseg(70,200)
                pos(18.0)
                getseg(70,503)
                getseg(4,200)
                with urllib.request.urlopen(base+'audio_00004.ts',timeout=10) as u:
                    assert u.read(1)==b'\x47'
                report['smoke_gate_verified']=True
                # Ensure all created real segments are MVTools in actual mode;
                # mock footage uses explicitly labeled mock_duplicate solely in smoke.
                if not ns.mock_video:
                    assert engine.fast_encodes==0
                assert engine.snapshot()['gate_2h']['denied_then_allowed_unique']>=1
                # A tiny direct HLS decode exercises the normal startup 200 path.
                pos(0.0)
                p=subprocess.run([ffmpeg,'-hide_banner','-v','error','-nostdin',
                     '-i',url,'-t','2','-map','0:v:0','-map','0:a:0','-f','null','-'],
                     capture_output=True,text=True,timeout=100)
                if p.returncode:raise RuntimeError('HLS startup decode failed: '+p.stderr[-650:])
                print('[2H SMOKE OK] 503 즉시 반환, 위치 변경 후 200, 인증, 시작구간 A/V 디코딩 (모의 영상만)',flush=True)
            else:
                if platform.system()=='Darwin' and not ns.no_open:
                    with contextlib.suppress(Exception):subprocess.run(['pbcopy'],input=url,text=True,capture_output=True,timeout=5)
                    if Path('/Applications/IINA.app').is_dir():
                        result=subprocess.run(['open','-a','/Applications/IINA.app',url],capture_output=True,text=True,timeout=15)
                        print('[2H IINA 열기]', '요청됨' if result.returncode==0 else '수동 열기 필요',flush=True)
                print('[2H 재생 URL] 클립보드에 복사됨. 수동 열기: IINA → URL 열기 → 붙여넣기')
                print('[2H 연결 확인] 재생 위치 보고 수신 확인 (최대 12초, 이 동안 IINA 재생 확인)',flush=True)
                check_started=time.monotonic()
                while time.monotonic()-check_started < 12.0:
                    if telemetry.sample_count >= 1 and telemetry.latest() is not None:
                        break
                    time.sleep(.25)
                if telemetry.sample_count==0 or telemetry.latest() is None:
                    report['handshake_timeout']=True
                    print('[2H 안전 중단] IINA 위치 통신이 연결되지 않았습니다. MVTools 대량 생성 전에 종료합니다.',flush=True)
                    print('[조치] 플러그인 v0.2.0 설치/활성화 → IINA 완전 종료(⌘Q) → IINA 재시작 후 재실행.',flush=True)
                    print('[조치] 기존 2E 진단 플러그인은 같은 ID로 업데이트됩니다. 중복 플러그인을 만들지 마세요.',flush=True)
                    return 3
                print('[2H 통신 확인] 첫 수신 %d건, 고부하 재생 시험 허용'%telemetry.sample_count,flush=True)
                test_around_seeks()
            report['telemetry']=telemetry.snapshot(list(engine.request_events))
            report['video']=engine.snapshot()
            report['request_gate']=report['video']['gate_2h']
            report['audio']=audio_manager.snapshot()
            report['success_exit']=True
            print('[2H RESULT] 위치 보고=%d, 먼 요청 503=%d, 빠른 복제=%d, 실제 MVTools=%d'%(
                report['telemetry']['reports_received'],
                engine.snapshot()['gate_2h']['counts'].get('denied',0),
                engine.fast_encodes,len(engine.mvtools_indices)),flush=True)
            return 0
        finally:
            report['elapsed_s']=round(time.monotonic()-started,3)
            report['telemetry']=telemetry.snapshot(list(engine.request_events))
            report['video']=engine.snapshot()
            report['request_gate']=report['video']['gate_2h']
            report['audio']=audio_manager.snapshot()
            (output/'2H_측정결과.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
            engine.close()
            server.shutdown();server.server_close();th.join(timeout=3)
            print('[2H 결과 저장]',output/'2H_측정결과.json',flush=True)
            print('[2H 정리] IINA.app과 원본 변경 없음',flush=True)


def main():
    p=argparse.ArgumentParser()
    p.add_argument('--input',type=Path)
    p.add_argument('--seconds',type=int,default=300)
    p.add_argument('--output-dir',type=Path)
    p.add_argument('--cache-mib',type=int,default=256)
    p.add_argument('--budget',type=int,default=400)
    p.add_argument('--no-open',action='store_true')
    p.add_argument('--mock-video',action='store_true')
    p.add_argument('--smoke',action='store_true')
    opts=p.parse_args()
    if opts.seconds!=300:p.error('2H는 5분 고정 시험입니다')
    try:return run(opts)
    except KeyboardInterrupt:
        print('[2H] 사용자 중단',flush=True);return 130
    except Exception:
        import traceback;traceback.print_exc();return 1

if __name__=='__main__':sys.exit(main())
