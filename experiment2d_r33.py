#!/usr/bin/env python3
"""IINA Motion experiment 2D R3.3: original 1080p MVTools video + proven R3.2 B audio.

This integrates the *same* B continuous-AAC encoder from R3.2, with the R3.1
on-demand MVTools video engine and unchanged stock-IINA HLS receiver.

Scope: up to 300 s only. Separate audio/video rendition seek behavior and actual
IINA auditory/visual sync are still experimental and MUST be validated on Mac.
"""
from __future__ import annotations

import argparse
import contextlib
from fractions import Fraction
import http.server
import json
import math
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

from experiment2d_r3 import (
    SEGMENT_SECONDS, SegmentEngine, Handler, analyze, found, ffms_env, choose,
    check_stream, get_stream_start, make_master, stamp,
)
from experiment2d_r32_audio_ab import build_continuous, seam_audit


class SinglePassAudio:
    """One AAC encoder for entire <=300 s; preserve identical R3.2-B segments.

    Constructed once before IINA opens. Keeps original R3.2-B codec settings,
    4s MPEG-TS fragment boundaries and single audio encoder throughout.
    """
    def __init__(self, source: Path, root: Path, ffmpeg: str, ffprobe: str, duration: int, audio_map='0:a:0'):
        self.source = source
        self.root = root
        self.count = math.ceil(duration / SEGMENT_SECONDS)
        self.duration = duration
        self.get_requests = 0
        self._guard = threading.Lock()
        print(f'[AUDIO B] {duration}초 전체를 AAC 인코더 1개로 연속 처리 중...', flush=True)
        self.stats = build_continuous(ffmpeg, ffprobe, source, root, duration, audio_map)
        # build_continuous() is exactly R3.2's listening-tested B path.
        # Adapt filenames to R3.1 Handler interface without re-encoding.
        for i in range(self.count):
            from_path = root / f'b_{i:05d}.ts'
            to_path = root / f'audio_{i:05d}.ts'
            if not from_path.is_file():
                raise RuntimeError(f'B audio segment #{i} missing')
            from_path.rename(to_path)
        manifest = (root/'b.m3u8').read_text(encoding='utf-8')
        manifest = manifest.replace('b_', 'audio_')
        (root/'audio.m3u8').write_text(manifest, encoding='utf-8')
        self._playlist = manifest.encode('utf-8')
        self.seams = seam_audit(ffprobe, root, 'audio', [32,64,96,128,160,192,224,256,288])
        for item in self.seams:
            if 'packet_boundary_gap_ms' not in item:
                raise RuntimeError(f'AAC seam probe missing at {item["boundary_s"]}s')
            # Single encoder should keep AAC packet timestamps continuous.
            # Treat >25ms as a structural warning/failure before listening.
            if abs(item['packet_boundary_gap_ms']) > 25:
                raise RuntimeError(f'AAC seam PTS discontinuity: {item}')
        print('[AUDIO B OK] encoder=1 / fragments=%d / %.2fs / 32·64s boundary packet delta=%s ms'%(
            self.count, self.stats['elapsed_s'],
            [s['packet_boundary_gap_ms'] for s in self.seams[:2]]), flush=True)

    def get(self, index: int) -> Path:
        if not 0 <= index < self.count:
            raise IndexError(index)
        with self._guard:
            self.get_requests += 1
        p=self.root/f'audio_{index:05d}.ts'
        if not p.is_file():
            raise RuntimeError('Continuous AAC fragment not found')
        return p

    def playlist(self) -> bytes:
        return self._playlist

    def snapshot(self):
        with self._guard:
            req=self.get_requests
        return {'strategy':'R3.2-B one uninterrupted AAC encoder; 4s HLS fragments',
                'encoder_passes':1, 'audio_requests':req,
                'fragments':self.count, 'preparation_s':self.stats['elapsed_s'],
                'boundary_packet_audit_ms':[
                    {'boundary_s':s['boundary_s'],'gap_ms':s['packet_boundary_gap_ms']} for s in self.seams],
                'gapless_listening_confirmed_in_AV':False,
                'note':'Byte-identical AAC TS fragments from R3.2-B; only renamed filenames.'}


def ask(prompt):
    try: return input('\n▶ '+prompt+'\n결과 입력 (정상/문제/애매, 또는 메모): ').strip()
    except EOFError:return '터미널 입력 없음'


def run(ns):
    ffmpeg,ffprobe,vspipe = (found(x) for x in ('ffmpeg','ffprobe','vspipe'))
    if not ffmpeg or not ffprobe or (not vspipe and not ns.mock_video):
        raise RuntimeError('ffmpeg/ffprobe/vspipe가 필요합니다. 이전 2D R3.1 환경을 확인하세요.')
    source = ns.input or (choose() if platform.system()=='Darwin' else None)
    if source is None:
        print('[취소] 원본 선택 취소');return 0
    if not source.is_file():raise RuntimeError('원본을 읽을 수 없습니다. NAS 연결을 확인하세요.')
    orig_dur,fps,video,has_audio = analyze(ffprobe,source)
    if orig_dur < ns.seconds:
        raise RuntimeError(f'원본 길이가 실험 길이 {ns.seconds}초보다 짧습니다.')
    if not 0 < fps < 45:raise RuntimeError('45fps 미만 원본만 지원합니다.')
    if not has_audio:raise RuntimeError('오디오 트랙이 없는 원본입니다.')
    if not ns.mock_video:
        if video['codec_name'] != 'h264' or video.get('color_transfer') in ('smpte2084','arib-std-b67') or '10' in (video.get('pix_fmt') or ''):
            raise RuntimeError('1080p H.264 SDR 8비트 원본만 지원합니다. HEVC/HDR는 아직 시험 범위 밖입니다.')
        if int(video.get('width') or 0) < 1920 or int(video.get('height') or 0) < 1080:
            raise RuntimeError('1920x1080 이상 H.264 원본을 선택해 주세요.')
    if ns.seconds < 120 or ns.seconds > 300 or ns.seconds % 4:
        raise RuntimeError('R3.3은 120~300초, 4초 배수만 지원합니다. 장편 45분 실험 금지.')

    result_dir=ns.output_dir or Path(__file__).resolve().parent/'2D_R3_3_결과'
    result_dir.mkdir(parents=True,exist_ok=True)
    print('=== IINA Motion 실험 2D R3.3: 1080p MVTools + R3.2-B 연속 AAC ===')
    print('순정 IINA.app · 사용자 플러그인 · NAS 원본 무수정 / 로컬 127.0.0.1 통신')
    print('영상:', video['codec_name'],f'{video.get("width")}x{video.get("height")}',
          '/ %.3ffps'%float(fps), '| 실험 길이',stamp(ns.seconds))
    print('오디오: 한 번에 %d초 AAC 인코딩, 32초마다 인코더 재시작 없음'%ns.seconds)
    print('영상: 기존 R3.1의 주문형 MVTools (4초 TS), 96초 밖은 탐색 진단용 복제 가능')
    print('주의: IINA의 선행 요청/빠른 탐색 문제는 아직 미해결. 이번 시험은 A/V 통합 검증에 집중.')
    print('실제 MVTools 영상 시험:', '아니오(모의 프레임 복제)' if ns.mock_video else '예', flush=True)
    env=ffms_env()
    start=time.monotonic()
    report={'experiment':'2D R3.3',
            'goal':'R3.2 listening-tested B single-encoder AAC + R3.1 on-demand MVTools 1080p',
            'source_path_saved':False,'source_codec':video['codec_name'],
            'source_fps':str(fps),'input_resolution':f'{video.get("width")}x{video.get("height")}',
            'test_duration_s':ns.seconds,'mock_video':ns.mock_video,
            'stock_iina_modified':False,'continuous_audio_prepared':False,
            'audio_video_renditions_separate':True,'feedback':{},'phases':[]}

    # First 300s B audio is prepared before IINA opens; no per-window AAC gaps.
    # Audio time is expected to be 3~10s on Mac for 5min, but is not guaranteed.
    with tempfile.TemporaryDirectory(prefix='iina-motion-r33-') as tmp:
        root=Path(tmp)
        audio_manager=SinglePassAudio(source,root,ffmpeg,ffprobe,ns.seconds)
        report['continuous_audio_prepared']=True
        report['audio']=audio_manager.snapshot()
        c=SegmentEngine(source,root,ffmpeg,ffprobe,vspipe,env,fps,0,ns.seconds,True,
            width=(min(320,int(video.get('width') or 320)) if ns.mock_video else 1920),
            cache_mib=ns.cache_mib,budget=ns.budget,seek_strategy='fast',mock_video=ns.mock_video)
        server=http.server.ThreadingHTTPServer(('127.0.0.1',0),Handler)
        server.daemon_threads=True
        server.engine=c;server.has_audio=True
        server.master=make_master(True)
        server.audio_manager=audio_manager
        server.audio_playlist=audio_manager.playlist()
        server.audio_strategy='R3.2-B single pass AAC; no 32s encoder restart'
        thread=threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        url=f'http://127.0.0.1:{server.server_address[1]}/master.m3u8'
        try:
            with urllib.request.urlopen(url, timeout=8) as r:master=r.read()
            if b'#EXT-X-STREAM-INF' not in master:raise RuntimeError('Master HLS invalid')
            for path in ('audio.m3u8','video.m3u8'):
                with urllib.request.urlopen(url.replace('master.m3u8',path),timeout=8) as r:
                    manifest=r.read()
                if manifest.count(b'#EXTINF:')!=c.count:
                    raise RuntimeError(f'{path} wrong segment count')
            # Prewarm only the first video segment, audio was already prepared.
            with urllib.request.urlopen(url.replace('master.m3u8','seg_00000.ts'),timeout=150) as r:
                if r.read(1)!=b'\x47':raise RuntimeError('First video not MPEG-TS')
            with urllib.request.urlopen(url.replace('master.m3u8','audio_00000.ts'),timeout=15) as r:
                if r.read(1)!=b'\x47':raise RuntimeError('First audio not MPEG-TS')
            v=check_stream(ffprobe,root/'seg_00000.ts',False)
            if not ns.mock_video and (int(v.get('width') or 0),int(v.get('height') or 0))!=(1920,1080):
                raise RuntimeError('Expected output 1920x1080')
            vpts=get_stream_start(ffprobe,root/'seg_00000.ts','v:0')
            apts=get_stream_start(ffprobe,root/'audio_00000.ts','a:0')
            if vpts is None or apts is None:raise RuntimeError('A/V first PTS unavailable')
            delta=round(apts-vpts,5)
            report['initial_av_delta_s']=delta
            if abs(delta)>0.065:raise RuntimeError(f'Initial A/V first PTS diff: {delta:+.5f}s')
            report['startup_preparation_s']=round(time.monotonic()-start,2)
            print(f'[STARTUP] 오디오 전체+첫 비디오 준비 {report["startup_preparation_s"]:.2f}초',flush=True)
            print('[SYNC] first A/V start delta: %+0.5f초'%delta,flush=True)
            print('[AUDIO SEAMS] '+str(audio_manager.snapshot()['boundary_packet_audit_ms']),flush=True)
            if ns.smoke:
                # Actual two-rendition HLS decode: video + audio together through
                # the same master URL that IINA will receive, across 32/64 s.
                print('[SMOKE] master.m3u8 영상+음성 70초 연속 디코딩 검사...',flush=True)
                probe=subprocess.run([ffmpeg,'-hide_banner','-nostdin','-v','error',
                    '-i',url,'-map','0:v:0','-map','0:a:0',
                    '-t','70','-f','null','-'],
                    capture_output=True,text=True,timeout=160)
                report['combined_hls_decode_70s']={'success':probe.returncode==0,
                    'stderr_tail':probe.stderr[-700:]}
                if probe.returncode:
                    raise RuntimeError('70초 영상+음성 동시 디코딩 실패: '+probe.stderr[-700:])
                print('[SMOKE OK] 영상+음성 70초 동시 디코딩, 32/64초 경계 통과',flush=True)
            if platform.system()=='Darwin' and not ns.no_open:
                subprocess.run(['pbcopy'],input=url,capture_output=True,text=True,timeout=5)
                if Path('/Applications/IINA.app').is_dir():
                    op=subprocess.run(['open','-a','/Applications/IINA.app',url],capture_output=True,text=True,timeout=15)
                    print('[IINA 열기]', '요청됨' if op.returncode==0 else '수동 URL 열기 필요',flush=True)
                else:print('[안내] /Applications/IINA.app이 없어서 직접 URL을 열어 주세요.',flush=True)
            print('[IINA 재생 주소]',url,flush=True)
            print('※ 영상과 음성이 함께 재생되는 것이 정상입니다. 영상이 없다면 오류로 알려 주세요.',flush=True)
            c.set_phase('처음 재생',0)
            if not ns.smoke:
                report['feedback']['first_and_seams']=ask('00:28~00:36, 01:00~01:08을 보며 음성 반복 및 입 모양 싱크 확인')
            report['phases'].append({'name':'first_and_seams','video':c.snapshot(),'audio':audio_manager.snapshot()})
            seek_sec=int(ns.seconds*.7)
            target=min(c.count-1,seek_sec//SEGMENT_SECONDS)
            c.set_phase('70% 탐색',seek_sec)
            c.process_segment(target,source='prewarm')
            with urllib.request.urlopen(url.replace('master.m3u8',f'audio_{target:05d}.ts'),timeout=15) as r:
                if r.read(1)!=b'\x47':raise RuntimeError('Seek audio not MPEG-TS')
            apts2=get_stream_start(ffprobe,root/f'audio_{target:05d}.ts','a:0')
            vpts2=get_stream_start(ffprobe,root/f'seg_{target:05d}.ts','v:0')
            report['seek_segment_index']=target
            report['seek_av_delta_s']=round(apts2-vpts2,5) if apts2 is not None and vpts2 is not None else None
            print(f'[SEEK CHECK] 목표 {stamp(seek_sec)} / 구간 #{target} / A/V PTS delta {report["seek_av_delta_s"]}초',flush=True)
            if report['seek_av_delta_s'] is None or abs(report['seek_av_delta_s'])>0.065:
                raise RuntimeError('Seek A/V PTS delta exceeds 65ms')
            if not ns.smoke:
                report['feedback']['seek_70pct']=ask(f'{stamp(seek_sec)} (70%) 지점으로 이동: 로딩·음성 싱크 확인')
            report['phases'].append({'name':'seek_70pct','video':c.snapshot(),'audio':audio_manager.snapshot()})
            c.set_phase('00:30 복귀',30)
            c.process_segment(30//SEGMENT_SECONDS,source='prewarm')
            if not ns.smoke:
                report['feedback']['back_30s']=ask('00:30으로 돌아와 00:32 경계 오디오 반복·싱크 확인')
            report['phases'].append({'name':'back_30s','video':c.snapshot(),'audio':audio_manager.snapshot()})
            report['video_final']=c.snapshot()
            report['audio_final']=audio_manager.snapshot()
            report['success_exit']=True
            print('[완료] 통합 실행 완료. 사용자 청감 결과는 JSON feedback 확인.',flush=True)
            return 0
        finally:
            report['elapsed_s']=round(time.monotonic()-start,2)
            report['video_final']=c.snapshot()
            report['audio_final']=audio_manager.snapshot()
            (result_dir/'2D_R3_3_측정결과.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
            c.close();server.shutdown();server.server_close();thread.join(timeout=3)
            print('[결과 저장]',result_dir/'2D_R3_3_측정결과.json',flush=True)
            print('[정리] IINA.app·원본 무변경, 임시 HLS 제거',flush=True)


def main():
    ap=argparse.ArgumentParser(description='IINA Motion 2D R3.3: R3.2-B continuous AAC + 1080p MVTools HLS')
    ap.add_argument('--input',type=Path,help='Mac picker if omitted')
    ap.add_argument('--seconds',type=int,default=300,help='120~300, multiple of 4; default=300')
    ap.add_argument('--output-dir',type=Path)
    ap.add_argument('--cache-mib',type=int,default=256)
    ap.add_argument('--budget',type=int,default=800)
    ap.add_argument('--no-open',action='store_true')
    ap.add_argument('--smoke',action='store_true',help='Automated local check: no human prompts')
    ap.add_argument('--mock-video',action='store_true',help='Synthetic duplicate frames (NOT MVTools) for code-path testing')
    args=ap.parse_args()
    if args.seconds<120 or args.seconds>300 or args.seconds%4:ap.error('seconds must be 120..300, multiple of 4')
    if args.cache_mib<64 or args.cache_mib>1024:ap.error('cache-mib must be 64..1024')
    if args.budget<150 or args.budget>2000:ap.error('budget must be 150..2000')
    try:return run(args)
    except KeyboardInterrupt:print('[중지] 사용자 중단');return 130
    except Exception as exc:
        import traceback
        traceback.print_exc()
        print('[ERROR] '+str(exc),file=sys.stderr,flush=True)
        return 1


if __name__=='__main__':sys.exit(main())
