#!/usr/bin/env python3
"""IINA Motion Experiment 2E: read-only playhead vs HLS request observation.

Retains the 2D R3.3 video and one-pass AAC engines. Never throttles or gates
requests: earlier 1E proved that doing so can deadlock a distant seek.
"""
from __future__ import annotations
import argparse
import bisect
from collections import deque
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
import urllib.parse
import urllib.request

from experiment2d_r33 import SinglePassAudio
from experiment2d_r3 import (
    Handler, SegmentEngine, analyze, check_stream, choose, ffms_env, found,
    get_stream_start, make_master, stamp,
)


class Telemetry:
    def __init__(self, engine):
        self.engine = engine
        self.lock = threading.Lock()
        self.samples = deque(maxlen=2400)
        self.jumps = deque(maxlen=60)
        self.rejected = 0
        self.sample_count = 0
        self.first_at = None
        self.last_position = None
        self.last_paused = None

    def push(self, position, paused, jump, kind):
        at = round(time.monotonic() - self.engine.started, 3)
        with self.lock:
            previous = self.last_position
            big_jump = previous is not None and abs(position - previous) >= 7
            sample = {'at_s': at, 'position_s': round(position,3),
                      'paused': paused, 'jump': previous is not None and bool(jump or big_jump), 'kind': kind}
            if sample['jump']:
                self.jumps.append({'at_s': at, 'from_s': previous,
                                   'to_s': round(position,3)})
            self.samples.append(sample)
            self.sample_count += 1
            self.last_position = position
            self.last_paused = paused
            if self.first_at is None: self.first_at = at
            n = self.sample_count
        if n == 1:
            print('[2E TELEMETRY] IINA 플러그인 연결 확인 (실제 재생 위치 수신)',flush=True)
        if sample['jump']:
            print('[2E SEEK EVENT] %.1fs -> %.1fs'%(previous,position),flush=True)
        return sample

    def snapshot(self, request_events):
        with self.lock:
            positions = list(self.samples)
            changes = list(self.jumps)
            count=self.sample_count
            first=self.first_at
            unauthorized=self.rejected
        times = [x['at_s'] for x in positions]
        near = ahead = behind = matched = unknown = 0
        examples = []
        # For each request, use the most recent report received BEFORE the request,
        # not a future position that would leak hindsight into the classification.
        for r in request_events:
            if r.get('source')!='http': continue
            t=float(r.get('at_s') or 0)
            idx=bisect.bisect_right(times,t)-1
            if idx<0 or t-times[idx]>4:
                unknown+=1;continue
            p=positions[idx]
            distance=4*int(r['index'])-p['position_s']
            matched+=1
            if distance>24:ahead+=1
            elif distance< -16:behind+=1
            else:near+=1
            if len(examples)<35:
                examples.append({'request_at_s':t,'segment':r['index'],
                                 'reported_playhead_s':p['position_s'],
                                 'ahead_s':round(distance,1),
                                 'telemetry_age_s':round(t-p['at_s'],2)})
        return {
            'connected': count>0,'reports_received':count,'first_report_elapsed_s':first,
            'reported_jumps':changes,'paused_last':positions[-1]['paused'] if positions else None,
            'samples_tail':positions[-50:],'unauthorized_requests':unauthorized,
            'http_request_comparison':{
                'matched_with_recent_playhead':matched,
                'unmatched_or_stale':unknown,
                'near_roughly_16s_back_24s_forward':near,
                'far_ahead_over_24s_suspected_prefetch':ahead,
                'far_behind_over_16s':behind,
                'examples':examples,
                'important':'HTTP requests do not prove frames were viewed. A request far ahead of last known position suggests speculative buffering, not certainty.'
            }
        }


class Handler2E(Handler):
    def do_GET(self):
        parsed=urllib.parse.urlsplit(self.path)
        if parsed.path!='/motion2e':
            return super().do_GET()
        args=urllib.parse.parse_qs(parsed.query,keep_blank_values=True)
        if args.get('token',[''])[0]!=self.server.telemetry_token:
            with self.server.telemetry.lock:self.server.telemetry.rejected+=1
            self.send_error(403, 'Invalid token'); return
        try:
            value=args.get('pos',[''])[0]
            pos=float(value)
            if not math.isfinite(pos) or not 0<=pos<=self.server.engine.duration+0.5:
                raise ValueError('out of range')
            paused=args.get('paused',['0'])[0]=='1'
            jump=args.get('jump',['0'])[0]=='1'
            kind=args.get('kind',['tick'])[0][:16]
            self.server.telemetry.push(pos,paused,jump,kind)
            return self.respond(b'{"ok":true}', 'application/json')
        except (ValueError,OverflowError,IndexError):
            self.send_error(400,'Invalid telemetry data')


def ask_done():
    print('\n▶ IINA에서 00:20 재생 → 03:30 탐색 → 00:30 복귀 → 일시정지/재개를 시험해 주세요.')
    print('   **터미널 Return은 모든 시험을 끝낸 뒤 딱 한 번만** 누르면 됩니다.')
    try:input('▶ 시험을 모두 마쳤다면 Return: ')
    except EOFError:print('[안내] 자동/비대화 실행')


def run(ns):
    ffmpeg,ffprobe,vspipe=(found(t) for t in ('ffmpeg','ffprobe','vspipe'))
    if not ffmpeg or not ffprobe or (not vspipe and not ns.mock_video):
        raise RuntimeError('ffmpeg, ffprobe, vspipe가 필요합니다 (모의영상은 vspipe 생략).')
    source=ns.input or (choose() if platform.system()=='Darwin' else None)
    if source is None:
        print('[취소] 영상 선택 취소');return 0
    if not source.is_file(): raise RuntimeError('NAS 원본에 접근할 수 없습니다.')
    length,fps,meta,audio=analyze(ffprobe,source)
    if length < ns.seconds:raise RuntimeError('원본 영상 길이가 시험 길이보다 짧습니다.')
    if not 0<fps<45 or not audio:raise RuntimeError('45fps 미만 영상 및 오디오가 필요합니다.')
    if not ns.mock_video:
        if meta.get('codec_name')!='h264' or '10' in (meta.get('pix_fmt') or '') or meta.get('color_transfer') in ('smpte2084','arib-std-b67'):
            raise RuntimeError('지금은 H.264 SDR 8-bit만 시험합니다.')
        if int(meta.get('width') or 0)<1920 or int(meta.get('height') or 0)<1080:
            raise RuntimeError('1080p 이상 원본이 필요합니다.')
    output=ns.output_dir or (Path(__file__).resolve().parent/'2E_결과')
    output.mkdir(parents=True,exist_ok=True)
    started=time.monotonic()
    report={'experiment':'2E','scope':'playhead read-only telemetry + same 2D R3.3 playback',
        'stock_iina_modified':False,'source_path_saved':False,'duration_s':ns.seconds,
        'output_fps':60,'mock_video':ns.mock_video,'token_saved':False,
        'actual_iina_seek_latency_not_measured':True,
        'warnings':['no request gating','no cache policy change','still 5 minute one-pass audio'],
        'success_exit':False}
    token=secrets.token_hex(16)
    env=ffms_env()
    with tempfile.TemporaryDirectory(prefix='iina-motion-2e-') as temp:
        root=Path(temp)
        manager=SinglePassAudio(source,root,ffmpeg,ffprobe,ns.seconds)
        engine=SegmentEngine(source,root,ffmpeg,ffprobe,vspipe,env,fps,0,ns.seconds,True,
                width=(min(320,int(meta.get('width') or 320)) if ns.mock_video else 1920),
                cache_mib=ns.cache_mib,budget=ns.budget,seek_strategy='fast',mock_video=ns.mock_video)
        engine.set_phase('처음 재생',0)
        telemetry=Telemetry(engine)
        srv=http.server.ThreadingHTTPServer(('127.0.0.1',0),Handler2E)
        srv.daemon_threads=True
        srv.engine=engine;srv.has_audio=True;srv.master=make_master(True)
        srv.audio_manager=manager;srv.audio_playlist=manager.playlist()
        srv.audio_strategy='R3.3 one-pass continuous AAC'
        srv.telemetry=telemetry;srv.telemetry_token=token
        th=threading.Thread(target=srv.serve_forever,daemon=True);th.start()
        root_url=f'http://127.0.0.1:{srv.server_address[1]}/'
        url=root_url+'master.m3u8?token='+token
        try:
            with urllib.request.urlopen(url,timeout=8) as h:
                assert b'#EXT-X-STREAM-INF' in h.read()
            with urllib.request.urlopen(root_url+'seg_00000.ts',timeout=140) as h:
                assert h.read(1)==b'\x47'
            with urllib.request.urlopen(root_url+'audio_00000.ts',timeout=10) as h:
                assert h.read(1)==b'\x47'
            check_stream(ffprobe,root/'seg_00000.ts',False)
            apts=get_stream_start(ffprobe,root/'audio_00000.ts','a:0')
            vpts=get_stream_start(ffprobe,root/'seg_00000.ts','v:0')
            if apts is None or vpts is None or abs(apts-vpts)>.065:
                raise RuntimeError('R3.3 A/V PTS alignment regression')
            prep=round(time.monotonic()-started,2)
            report['startup_preparation_s']=prep
            report['initial_av_delta_s']=round(apts-vpts,5)
            print('[2E STARTUP] 준비 %.2fs; A/V PTS diff %.4fs'%(prep,apts-vpts),flush=True)
            print('[2E] Motion 2E 진단 플러그인이 연결되어야 재생 위치를 자동 수신합니다.')
            print('[2E] 이번 버전은 요청을 차단하지 않으며, 영상과 오디오 방식은 R3.3 그대로입니다.')
            if ns.smoke:
                # Unit smoke: exercise 403 authorization, event transport and a distant seek.
                try:
                    urllib.request.urlopen(root_url+'motion2e?token=invalid&pos=12',timeout=8)
                    raise AssertionError('Telemetry accepted invalid token')
                except urllib.error.HTTPError as e:
                    assert e.code==403
                for pos in (1.0,2.4,209.8,210.0,30.0):
                    path=root_url+'motion2e?token='+token+'&pos='+str(pos)+'&paused=0&jump='+('1' if pos in (209.8,30.0) else '0')
                    with urllib.request.urlopen(path,timeout=8) as h: assert h.status==200
                with urllib.request.urlopen(root_url+'seg_00052.ts',timeout=100) as h:
                    assert h.read(1)==b'\x47'
                with urllib.request.urlopen(root_url+'audio_00052.ts',timeout=10) as h:
                    assert h.read(1)==b'\x47'
                # Decode both renditions from master for 8 seconds.
                ff=subprocess.run([ffmpeg,'-hide_banner','-v','error','-nostdin','-i',url,
                    '-t','8','-map','0:v:0','-map','0:a:0','-f','null','-'],
                    capture_output=True,text=True,timeout=150)
                report['smoke_hls_both_tracks']=ff.returncode==0
                if ff.returncode:raise RuntimeError('HLS decode smoke error: '+ff.stderr[-800:])
                print('[SMOKE OK] 2E HTTP/토큰/멀티트랙 HLS/탐색 구간 생성 통과',flush=True)
            else:
                if platform.system()=='Darwin' and not ns.no_open:
                    with contextlib.suppress(Exception):subprocess.run(['pbcopy'],input=url,text=True,capture_output=True,timeout=5)
                    if Path('/Applications/IINA.app').is_dir():
                        op=subprocess.run(['open','-a','/Applications/IINA.app',url],text=True,capture_output=True,timeout=15)
                        print('[IINA 열기]', '요청됨' if op.returncode==0 else '수동 열기 필요',flush=True)
                print('[IINA URL] 복사됨 (Ctrl/Cmd+V로 IINA의 URL 열기에서 붙여넣기)',flush=True)
                print('[중요] 플러그인 작동 시 IINA OSD에 Motion 2E: 재생 위치 통신 정상 표시')
                ask_done()
            events=list(engine.request_events)
            report['telemetry']=telemetry.snapshot(events)
            report['video']=engine.snapshot()
            report['audio']=manager.snapshot()
            report['success_exit']=True
            if report['telemetry']['connected']:
                comp=report['telemetry']['http_request_comparison']
                print('[2E] 위치 보고 %d건, 탐색 감지 %d건, 선행 의심 HTTP 요청 %d건'%(report['telemetry']['reports_received'],
                      len(report['telemetry']['reported_jumps']),comp['far_ahead_over_24s_suspected_prefetch']),flush=True)
            else:
                print('[2E] 위치 보고 0건 — 진단 플러그인 설치/활성화와 시험 URL 확인 필요.',flush=True)
            return 0
        finally:
            report['elapsed_s']=round(time.monotonic()-started,2)
            report['telemetry']=telemetry.snapshot(list(engine.request_events))
            report['video']=engine.snapshot()
            report['audio']=manager.snapshot()
            p=output/'2E_측정결과.json'
            p.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
            engine.close();srv.shutdown();srv.server_close();th.join(timeout=3)
            print('[결과 저장]',p,flush=True)
            print('[정리] 순정 IINA.app / NAS 원본 / IINA 재생 설정 변경 없음',flush=True)


def main():
    ap=argparse.ArgumentParser()
    ap.add_argument('--input',type=Path)
    ap.add_argument('--seconds',type=int,default=300)
    ap.add_argument('--output-dir',type=Path)
    ap.add_argument('--cache-mib',type=int,default=256)
    ap.add_argument('--budget',type=int,default=800)
    ap.add_argument('--no-open',action='store_true')
    ap.add_argument('--mock-video',action='store_true')
    ap.add_argument('--smoke',action='store_true')
    ns=ap.parse_args()
    if ns.seconds!=300:ap.error('2E is a bounded 300-second experiment')
    try:return run(ns)
    except KeyboardInterrupt: print('[중단] 사용자 요청');return 130
    except Exception as e:
        import traceback
        traceback.print_exc()
        print('[2E ERROR]',str(e),file=sys.stderr,flush=True)
        return 1

if __name__=='__main__':sys.exit(main())
