#!/usr/bin/env python3
"""IINA Motion 2D R3.2 — audio-only A/B experiment, stock IINA remains untouched.

A: import AudioWindowManager directly from 2D R3.1 (32 s independent encoders).
B: one uninterrupted 5 min AAC encoder, split into HLS TS on one muxer.

This specifically tests audio-window seams; it does not test A/V sync or MVTools.
"""
from __future__ import annotations
import argparse
import contextlib
import http.server
import json
import math
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from experiment2d_r3 import AudioWindowManager, analyze, found

SEG_SECONDS=4


def packet_edges(ffprobe: str, file: Path):
    p=subprocess.run([ffprobe,'-v','error','-select_streams','a:0',
        '-show_entries','packet=pts_time,duration_time','-of','json',str(file)],
        capture_output=True,text=True,timeout=25)
    if p.returncode:
        return {'error':p.stderr[-300:]}
    try:
        packets=json.loads(p.stdout)['packets']
        packets=[(float(x['pts_time']),float(x.get('duration_time') or 0)) for x in packets if 'pts_time' in x]
        if not packets:return {'error':'no packets'}
        return {'first_pts':round(packets[0][0],6),'last_end_pts':round(packets[-1][0]+packets[-1][1],6),
                'packets':len(packets)}
    except (KeyError,TypeError,ValueError) as e:
        return {'error':str(e)}


def check_audio(ffprobe: str, file: Path):
    p=subprocess.run([ffprobe,'-v','error','-select_streams','a:0',
        '-show_entries','stream=codec_name,sample_rate,channels,start_time',
        '-of','json',str(file)],capture_output=True,text=True,timeout=30)
    if p.returncode:raise RuntimeError('ffprobe audio failed: '+p.stderr[-300:])
    o=json.loads(p.stdout)
    streams=o.get('streams') or []
    if not streams or streams[0].get('codec_name')!='aac':
        raise RuntimeError('Expected AAC audio in '+str(file))
    return streams[0]


def build_continuous(ffmpeg,ffprobe,source,root,duration,audio_map='0:a:0'):
    """Exactly one FFmpeg/AAC invocation for B, HLS on one continuous clock."""
    temp=root/'B_continuous'
    temp.mkdir(parents=True,exist_ok=True)
    cmd=[ffmpeg,'-hide_banner','-nostdin','-y','-v','error',
         '-i',str(source),'-map',audio_map,'-vn',
         '-af',f'aresample=async=1:first_pts=0,atrim=duration={duration:.6f},asetpts=PTS-STARTPTS',
         '-ar','48000','-ac','2','-c:a','aac','-b:a','160k','-t',f'{duration:.6f}',
         '-muxdelay','0','-muxpreload','0','-output_ts_offset','0',
         '-f','hls','-hls_time',str(SEG_SECONDS),'-hls_list_size','0',
         '-hls_playlist_type','vod','-hls_segment_type','mpegts',
         '-hls_segment_filename',str(temp/'part_%05d.ts'),str(temp/'raw_playlist.m3u8')]
    t0=time.monotonic()
    res=subprocess.run(cmd,capture_output=True,text=True,timeout=180)
    if res.returncode or not (temp/'raw_playlist.m3u8').exists():
        raise RuntimeError('B single-encoder ffmpeg failed: '+res.stderr[-1000:])
    n=math.ceil(duration/SEG_SECONDS)
    parts=sorted(temp.glob('part_*.ts'))
    if len(parts)<n:
        raise RuntimeError(f'B: expected at least {n} segments, got {len(parts)}: '+res.stderr[-250:])
    for i in range(n):
        source_part=temp/f'part_{i:05d}.ts'
        if not source_part.exists():raise RuntimeError(f'B: segment #{i} missing')
        source_part.rename(root/f'b_{i:05d}.ts')
    # Format a VOD playlist with exactly the same nominal 4 s slots as A.
    # Residual AAC padding after the last requested segment is intentionally omitted.
    lines=['#EXTM3U','#EXT-X-VERSION:3','#EXT-X-TARGETDURATION:4',
           '#EXT-X-MEDIA-SEQUENCE:0','#EXT-X-PLAYLIST-TYPE:VOD']
    for i in range(n):
        lines+= [f'#EXTINF:{min(SEG_SECONDS,duration-i*SEG_SECONDS):.3f},',f'b_{i:05d}.ts']
    lines.append('#EXT-X-ENDLIST')
    (root/'b.m3u8').write_text('\n'.join(lines)+'\n',encoding='utf-8')
    return {'elapsed_s':round(time.monotonic()-t0,3),'encoder_passes':1,
            'segments_written':n,'extra_tail_segments_ignored':len(parts)-n,
            'audio_codec':check_audio(ffprobe,root/'b_00000.ts')}


def seam_audit(ffprobe,root,prefix,seconds_to_check):
    entries=[]
    for boundary in seconds_to_check:
        i=boundary//SEG_SECONDS
        left=root/f'{prefix}_{i-1:05d}.ts'
        right=root/f'{prefix}_{i:05d}.ts'
        if not (left.is_file() and right.is_file()):continue
        l=packet_edges(ffprobe,left)
        r=packet_edges(ffprobe,right)
        entry={'boundary_s':boundary,'left':l,'right':r}
        if 'last_end_pts' in l and 'first_pts' in r:
            entry['packet_boundary_gap_ms']=round((r['first_pts']-l['last_end_pts'])*1000,3)
        entries.append(entry)
    return entries


class LocalAudioServer(http.server.BaseHTTPRequestHandler):
    server_version='IINA-Motion-2D-R3.2-AB'
    def do_HEAD(self): self._handle(head=True)
    def do_GET(self): self._handle(head=False)
    def _handle(self,head):
        url=urllib.parse.urlsplit(self.path).path
        if url in ('/a.m3u8','/b.m3u8'):
            target=self.server.root/url.lstrip('/')
            ctype='application/vnd.apple.mpegurl'
        elif re.fullmatch(r'/(?:audio|b)_\d{5}\.ts',url):
            target=self.server.root/url.lstrip('/')
            ctype='video/mp2t'
        else:
            self.send_error(404);return
        if not target.is_file():self.send_error(404);return
        data=None if head else target.read_bytes()
        self.send_response(200)
        self.send_header('Content-Type',ctype)
        self.send_header('Content-Length',str(target.stat().st_size if head else len(data)))
        self.send_header('Cache-Control','no-store')
        self.end_headers()
        if data is not None:
            with contextlib.suppress(ConnectionResetError,BrokenPipeError):self.wfile.write(data)
    def log_message(self,fmt,*args):pass


def open_iina(url,skip):
    print('[IINA URL]',url,flush=True)
    if platform.system()=='Darwin' and not skip:
        app=Path('/Applications/IINA.app')
        if app.is_dir():
            subprocess.run(['open','-a',str(app),url],capture_output=True,text=True,timeout=15)
        else:
            subprocess.run(['open',url],capture_output=True,text=True,timeout=15)
        p=subprocess.run(['pbcopy'],input=url,text=True,capture_output=True,timeout=5)
        print('[안내] 주소를 클립보드에 복사했어요. 열리지 않으면 IINA → URL 열기 → 붙여넣기.',flush=True)
    elif not skip:
        print('[안내] macOS 외 테스트: URL을 일반 미디어 플레이어에서 열어 보세요.',flush=True)


def prompt(text):
    try:return input(text).strip()
    except EOFError:return '(not tested)'


def choose_audio():
    script='POSIX path of (choose file with prompt "IINA Motion R3.2: 오디오 A/B 비교할 영상 선택")'
    p=subprocess.run(['osascript','-e',script],capture_output=True,text=True,timeout=180)
    if p.returncode:
        if '-128' in p.stderr or 'cancel' in p.stderr.lower():return None
        raise RuntimeError('파일 선택 실패: '+p.stderr[-300:])
    return Path(p.stdout.strip())


def run(ns):
    ffmpeg,ffprobe=(found(n) for n in ('ffmpeg','ffprobe'))
    if not ffmpeg or not ffprobe:raise RuntimeError('ffmpeg/ffprobe가 필요합니다.')
    if ns.seconds<120 or ns.seconds>300 or ns.seconds%4:
        raise RuntimeError('--seconds는 120~300 사이 4초 배수여야 합니다.')
    source=ns.input
    if source is None:
        if platform.system()!='Darwin':raise RuntimeError('macOS 외에서는 --input 경로가 필요합니다.')
        source=choose_audio()
    if source is None:
        print('[취소] 파일을 선택하지 않았습니다.');return 0
    if not source.is_file():raise RuntimeError('원본을 읽을 수 없습니다: '+str(source))
    dur,fps,v,has_audio=analyze(ffprobe,source)
    if not has_audio:raise RuntimeError('오디오 트랙이 없는 영상입니다.')
    if dur<ns.seconds:raise RuntimeError(f'원본이 {ns.seconds}초보다 짧습니다.')
    # No source path saved in persistent result JSON.
    result_dir=ns.output_dir or Path(__file__).resolve().parent/'2D_R3_2_결과'
    result_dir.mkdir(parents=True,exist_ok=True)
    report={'experiment':'2D R3.2','purpose':'Audio-only A/B at 32s window seams',
            'sample_seconds':ns.seconds,'boundary_seconds':[32,64],
            'source_path_saved':False,'source_container_codec':v['codec_name'],
            'A':'R3.1 AudioWindowManager, 32s independent AAC encoders + 4s preroll',
            'B':'one AAC encoder pass over entire selected duration; 4s HLS segments',
            'mvtools_processed':False,'stock_iina_modified':False}
    t0=time.monotonic()
    with tempfile.TemporaryDirectory(prefix='iina-motion-r32-ab-') as tmp:
        root=Path(tmp)
        print('=== IINA Motion 2D R3.2 : 오디오 경계 A/B 진단 ===',flush=True)
        print('원본 오디오 같은 처음',ns.seconds,'초 / 32·64초 경계 확인 / IINA 앱 수정 없음',flush=True)
        print('[A] R3.1과 동일한 32초 독립 AAC 인코딩...',flush=True)
        mgr=AudioWindowManager(source,root,ffmpeg,ffprobe,ns.seconds)
        for index in range(math.ceil(ns.seconds/SEG_SECONDS)):
            mgr.get(index)
        (root/'a.m3u8').write_bytes(mgr.playlist())
        report['A_metrics']=mgr.snapshot()
        print('[B] 전체',ns.seconds,'초 AAC 인코더 1회 + HLS 조각 생성...',flush=True)
        report['B_metrics']=build_continuous(ffmpeg,ffprobe,source,root,ns.seconds)
        report['boundaries']={
            'A':seam_audit(ffprobe,root,'audio',[32,64]),
            'B':seam_audit(ffprobe,root,'b',[32,64])}
        # Check HLS expected counts and fetch a sample over actual HTTP.
        server=http.server.ThreadingHTTPServer(('127.0.0.1',0),LocalAudioServer)
        server.daemon_threads=True;server.root=root
        thread=threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        base=f'http://127.0.0.1:{server.server_address[1]}'
        report['startup_build_seconds']=round(time.monotonic()-t0,2)
        report['listening_assessment']={}
        try:
            for var,name in [('A','a.m3u8'),('B','b.m3u8')]:
                with urllib.request.urlopen(base+'/'+name,timeout=5) as response:
                    p=response.read()
                    expected=math.ceil(ns.seconds/SEG_SECONDS)
                    if p.count(b'#EXTINF:')!=expected:
                        raise RuntimeError(f'{var} HLS segment count: wanted {expected}, got {p.count(b"#EXTINF:")}')
            # Decode enough playback time to cross both the 32 s and 64 s seams.
            # This checks structural decodability only; it cannot replace listening.
            report['decode_probes']={}
            for variant in ('a','b'):
                probe=subprocess.run([ffmpeg,'-hide_banner','-nostdin','-v','error',
                    '-i',base+'/'+variant+'.m3u8','-t','70',
                    '-map','0:a:0','-f','null','-'],capture_output=True,text=True,timeout=60)
                report['decode_probes'][variant]={'success':probe.returncode==0,
                    'ffmpeg_stderr_tail':probe.stderr[-250:]}
                if probe.returncode:
                    raise RuntimeError(f'{variant.upper()} playback/decoding probe failed: '+probe.stderr[-600:])
            print('[OK] A/B HLS가 70초 이상 연속 디코딩됨 (32초·64초 경계 통과).',flush=True)
            for var,name in [('A','a.m3u8'),('B','b.m3u8')]:
                print('\n'+'='*57,flush=True)
                print(f'[{var}] '+('기존 R3.1 분할 오디오' if var=='A' else '수정 후보: 5분 단일 인코딩'),flush=True)
                print('※ 영상 없는 오디오만의 A/B 진단입니다. MVTools·영상은 시험하지 않습니다.',flush=True)
                if var=='B':
                    print('[안내] A 재생을 반드시 정지/닫은 다음 B를 재생해 주세요.',flush=True)
                open_iina(base+'/'+name,ns.no_open)
                if not ns.no_open:
                    print('IINA에서 00:28~00:36, 01:00~01:08을 각각 듣고 비교하세요.',flush=True)
                    prompt('청취 완료 후 Return... ')
                    answer=prompt(f'[{var}] 32초·64초 부근에 반복/겹침이 느껴졌나요? (예/아니오/애매): ')
                    report['listening_assessment'][var]=answer
                else:
                    report['listening_assessment'][var]='not tested (--no-open)'
            print('\n[진단] AAC 패킷 경계 간격(+)은 공백, (-)는 패킷 시간 겹침입니다.',flush=True)
            for var in ('A','B'):
                for seam in report['boundaries'][var]:
                    print(f'[{var}] {seam["boundary_s"]}초 : '+
                          (f'{seam.get("packet_boundary_gap_ms"):+.3f}ms' if 'packet_boundary_gap_ms' in seam else '측정 불가'),flush=True)
            print('[주의] 패킷 시간 차이만으로 실제 청감 중복을 증명할 수는 없습니다.',flush=True)
            report['hls_server_checked']=True
        finally:
            server.shutdown();server.server_close();thread.join(timeout=3)
        report['elapsed_s']=round(time.monotonic()-t0,2)
        output=result_dir/'2D_R3_2_오디오AB_측정결과.json'
        output.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
        print('[완료] JSON 저장:',output,flush=True)
        print('[정리] 오디오 HLS 임시 파일 삭제 예정. NAS 원본·IINA 수정 없음.',flush=True)
    return 0


def main():
    p=argparse.ArgumentParser(description='IINA Motion 2D R3.2 audio-window A/B listening test')
    p.add_argument('--input',type=Path,help='Video file with audio; macOS picker if omitted')
    p.add_argument('--seconds',type=int,default=300,help='120..300, multiple of 4; default 300')
    p.add_argument('--output-dir',type=Path)
    p.add_argument('--no-open',action='store_true',help='Build both variants, audit, do not open IINA')
    args=p.parse_args()
    try:return run(args)
    except KeyboardInterrupt:
        print('\n[사용자 중단]');return 130
    except Exception as exc:
        import traceback
        traceback.print_exc()
        print('[오류]',exc,file=sys.stderr,flush=True)
        return 1


if __name__=='__main__':sys.exit(main())
