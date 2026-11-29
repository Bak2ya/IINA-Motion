#!/usr/bin/env python3
"""IINA Motion experiment 2D R3: lazy 32-second audio windows, guided seek diagnostics.

No IINA.app, plugin, Homebrew or macOS preferences modifications.
Local HLS VOD experiment; all original files are read-only.
"""
from __future__ import annotations
import argparse
import collections
import contextlib
from fractions import Fraction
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
from frame_timeline import RAW_LIMIT, RENDER_SCRIPT, TimelineError, constant_spacing, decoded_clock

SEGMENT_SECONDS = 4
MAX_WINDOW = 2700  # Long-form test remains capped at 45 minutes
AUDIO_WINDOW_SECONDS = 32  # Eight 4-second segments, one AAC encoder per window
VIRTUAL_SCRIPT = '''import vapoursynth as vs
core=vs.core
source=core.ffms2.Source(source=SOURCE, cache=False)
source=core.std.AssumeFPS(source, fpsnum=FPS_NUM, fpsden=FPS_DEN)
sup=core.mv.Super(source,pel=1,sharp=1)
bw=core.mv.Analyse(sup,isb=True,blksize=32,overlap=8,search=3,searchparam=1,pelsearch=1)
fw=core.mv.Analyse(sup,isb=False,blksize=32,overlap=8,search=3,searchparam=1,pelsearch=1)
flow=core.mv.FlowFPS(source,sup,bw,fw,num=60,den=1,blend=False)
first=round(PRE_ROLL*60)
need=round(DURATION*60)
if flow.num_frames < first+need:
    raise RuntimeError("MVTools frame shortage %d < %d" % (flow.num_frames,first+need))
core.std.Trim(flow,first=first,length=need).set_output()
'''

RAW_INPUT_LIMIT = 384 * 1024 * 1024
RAW_INPUT_SCRIPT = """import ctypes
import sys
import time
data=sys.stdin.buffer
header=data.readline(512).split()
if not header or header[0]!=b'YUV4MPEG2' or b'C420jpeg' not in header or b'XCOLORRANGE=FULL' in header:
    raise RuntimeError('Unexpected raw YUV420 header')
fields={part[:1]:part[1:] for part in header[1:]}
w=int(fields[b'W'])
h=int(fields[b'H'])
if w<2 or h<2 or w%2 or h%2:
    raise RuntimeError('Invalid source dimensions')
size=w*h*3//2
frames=[]
while marker:=data.readline(512):
    if marker!=b'FRAME\\n' or (len(frames)+1)*size>RAW_INPUT_LIMIT:
        raise RuntimeError('Invalid or oversized raw clip')
    payload=data.read(size)
    if len(payload)!=size:
        raise RuntimeError('Incomplete raw frame')
    frames.append(payload)
if not frames:
    raise RuntimeError('Empty raw clip')
print('MOTION_RAW_INPUT_READY',time.monotonic(),file=sys.stderr,flush=True)

source=core.std.BlankClip(width=w,height=h,format=vs.YUV420P8,
                         length=len(frames),fpsnum=FPS_NUM,fpsden=FPS_DEN)
def select_frame(n,f):
    output=f.copy()
    origin=ctypes.cast(ctypes.c_char_p(frames[n]),ctypes.c_void_p).value
    for plane in range(3):
        width=w if plane==0 else w//2
        height=h if plane==0 else h//2
        stride=output.get_stride(plane)
        target=output.get_write_ptr(plane).value
        if stride==width:
            ctypes.memmove(target,origin,width*height)
        else:
            for row in range(height):
                ctypes.memmove(target+row*stride,origin+row*width,width)
        origin+=width*height
    return output

source=core.std.ModifyFrame(source,clips=source,selector=select_frame)"""
RAW_VIRTUAL_SCRIPT = VIRTUAL_SCRIPT.replace('source=core.ffms2.Source(source=SOURCE, cache=False)',RAW_INPUT_SCRIPT)


def stamp(sec):
    sec = max(0, int(sec))
    return f'{sec//3600:02d}:{sec//60%60:02d}:{sec%60:02d}'

def found(n):
    for c in (shutil.which(n), '/opt/homebrew/bin/'+n, '/usr/local/bin/'+n):
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return None

def choose():
    p = subprocess.run(['osascript', '-e',
        'POSIX path of (choose file with prompt "실험 2D: 장편 1080p 보간용 NAS 원본 영상 선택")'],
        text=True, capture_output=True, timeout=150)
    if p.returncode:
        if '-128' in p.stderr or 'cancel' in p.stderr.lower():
            return None
        raise RuntimeError('파일 선택 오류: '+p.stderr[-300:])
    return Path(p.stdout.strip())

def analyze(ffprobe, source):
    r = subprocess.run([ffprobe,'-v','error','-show_entries',
        'format=duration:stream=index,codec_type,codec_name,width,height,avg_frame_rate,r_frame_rate,time_base,pix_fmt,color_transfer,sample_aspect_ratio,duration:stream_side_data=rotation:stream_disposition=attached_pic',
        '-of','json',str(source)], capture_output=True, text=True, timeout=60)
    if r.returncode:
        raise RuntimeError('원본 분석 실패: '+r.stderr[-700:])
    o = json.loads(r.stdout)
    v = next((s for s in o.get('streams',[]) if s.get('codec_type')=='video' and not s.get('disposition',{}).get('attached_pic')), None)
    if not v:
        raise RuntimeError('비디오 트랙을 찾을 수 없습니다.')
    duration = float(o.get('format',{}).get('duration') or 0)
    fps = Fraction(v.get('avg_frame_rate') or '0/1')
    audio_indices=[s['index'] for s in o.get('streams',[]) if s.get('codec_type')=='audio']
    v=dict(v, audio_tracks=len(audio_indices),audio_indices=audio_indices,
           subtitle_tracks=sum(s.get('codec_type')=='subtitle' for s in o.get('streams',[])),
           video_tracks=sum(s.get('codec_type')=='video' for s in o.get('streams',[])))
    audio = bool(v['audio_tracks'])
    return duration, fps, v, audio

def ffms_env():
    env = os.environ.copy()
    if env.get('VAPOURSYNTH_EXTRA_PLUGIN_PATH'):
        print('[FFMS2] 기존 임시 환경변수 사용:', env['VAPOURSYNTH_EXTRA_PLUGIN_PATH'], flush=True)
        return env
    for parent in ('/opt/homebrew/opt/ffms2','/usr/local/opt/ffms2'):
        for d in sorted(Path(parent).glob('lib/python*/site-packages/vapoursynth/plugins')):
            if (d/'libffms2.dylib').is_file():
                env['VAPOURSYNTH_EXTRA_PLUGIN_PATH'] = str(d)
                print('[FFMS2] 플러그인 탐색 경로 자동 연결(이번 실행에만):', d, flush=True)
                return env
    print('[안내] FFMS2 추가 경로 없음. 기본 플러그인 경로로 시도합니다.', flush=True)
    return env

class ObsoletePrewarm(Exception):
    pass


class SegmentRequestCancelled(Exception):
    pass


class SegmentEngine:
    def __init__(self,source,root,ffmpeg,ffprobe,vspipe,env,fps,origin,duration,audio,width=960,cache_mib=256,budget=420,seek_strategy="fast",mock_video=False):
        self.mock_video=mock_video
        self.raw_height=None
        self.raw_slot=threading.Lock()
        self.request_context=threading.local()
        self.pts_video=False
        self.verify_cfr=False
        self.pts_counts=collections.Counter()
        # Optional diagnostic overlay. Disabled for all historical experiments.
        self.fast_marker=False
        self.source=source;self.root=root;self.ffmpeg=ffmpeg;self.ffprobe=ffprobe;self.vspipe=vspipe
        self.env=env; self.fps=fps;self.origin=origin;self.duration=duration;self.audio=audio;self.width=width
        self.count=math.ceil(duration/SEGMENT_SECONDS)
        self.locks=[threading.Lock() for _ in range(self.count)]
        self.sem=threading.Semaphore(2)
        self.guard=threading.Lock()
        self.requests=collections.Counter(); self.generated={};self.failures={};self.times=[]
        self.cache_hits=0;self.active=set();self.stop=threading.Event();self.started=time.monotonic()
        self.cache_limit=int(cache_mib*1024*1024)
        self.budget=budget
        self.seek_strategy=seek_strategy
        self.seek_hint=0 # The guided test starts at 00:00; distant speculative reads are fast
        self.phase="initial"
        self.request_events=collections.deque(maxlen=1500)
        self.http_responses=collections.deque(maxlen=1500)
        self.fast_encodes=0
        self.fast_indices=set()
        self.mvtools_indices=set()
        self.segment_modes={}
        self.upgrades=0
        self.lru=collections.OrderedDict()
        self.cache_bytes=0
        self.peak_cache_bytes=0
        self.seen_generated=set()
        self.total_encodes=0
        self.re_encodes=0
        self.evictions=0
        self.budget_exceeded=0

    def playlist(self):
        lines=['#EXTM3U','#EXT-X-VERSION:3','#EXT-X-TARGETDURATION:4',
               '#EXT-X-MEDIA-SEQUENCE:0','#EXT-X-PLAYLIST-TYPE:VOD','#EXT-X-INDEPENDENT-SEGMENTS']
        for i in range(self.count):
            n=min(SEGMENT_SECONDS,max(0.001,self.duration-i*SEGMENT_SECONDS))
            lines+=['#EXTINF:%.3f,'%n, 'seg_%05d.ts'%i]
        lines.append('#EXT-X-ENDLIST')
        return ('\n'.join(lines)+'\n').encode()

    def register(self,p):
        with self.guard:
            self.active.add(p)
            if self.stop.is_set():
                with contextlib.suppress(ProcessLookupError):
                    p.terminate()
    def unregister(self,p):
        with self.guard:self.active.discard(p)

    def record_work_stage(self, stage, duration):
        pass

    @contextlib.contextmanager
    def segment_request(self, cancelled):
        self.request_context.cancelled=cancelled
        try:
            yield
        finally:
            del self.request_context.cancelled

    def check_segment_request(self):
        cancelled=getattr(self.request_context,'cancelled',None)
        if cancelled is not None and cancelled():
            raise SegmentRequestCancelled()

    def wait_for_segment_process(self, process, timeout):
        if getattr(self.request_context,'cancelled',None) is None:
            return process.wait(timeout=timeout)
        deadline=time.monotonic()+timeout
        while True:
            self.check_segment_request()
            remaining=deadline-time.monotonic()
            if remaining<=0:
                raise subprocess.TimeoutExpired(process.args,timeout)
            try:
                return process.wait(timeout=min(.10,remaining))
            except subprocess.TimeoutExpired:
                continue

    def run(self,cmd,log,timeout=60,env=None):
        with log.open('ab') as fp:
            p=subprocess.Popen(cmd,stdout=fp,stderr=subprocess.STDOUT,env=env)
            self.register(p)
            try:
                try:rc=self.wait_for_segment_process(p,timeout)
                except subprocess.TimeoutExpired:
                    p.kill();p.wait();raise RuntimeError('처리 시간 %d초 초과'%timeout)
                except SegmentRequestCancelled:
                    p.kill();p.wait();raise
            finally:self.unregister(p)
        if rc!=0:
            raise RuntimeError('%s 종료 코드 %d: %s'%(Path(cmd[0]).name,rc,log.read_text(errors='replace')[-450:]))

    def set_phase(self, name, seek_seconds=None):
        with self.guard:
            self.phase=name
            self.seek_hint=(int(seek_seconds//SEGMENT_SECONDS) if seek_seconds is not None else None)
        print('[SEEK] phase=%s / target=%s / strategy=%s'%(name,
              stamp(seek_seconds) if seek_seconds is not None else 'normal',self.seek_strategy),flush=True)

    def preferred_mode(self, i):
        # During the explicitly guided seek ONLY, quickly pass through remote
        # discarded preroll chunks. At and near the selected point use MVTools.
        # Normal playback always generates actual motion-compensated frames.
        with self.guard:
            hint=self.seek_hint
        if self.seek_strategy=='fast' and hint is not None:
            # In the guided initial test, playback is checked up to 01:10.
            # Give the first 96s true MVTools; distant speculative prefetch
            # receives a faster duplicate.  Beyond the guided window there
            # is NO proven playhead telemetry, so quality can fall back.
            if self.phase=='처음 재생':
                if i>=24:return 'fast_seek_duplicate'
                return 'mvtools'
            # After guided seeks allow ~32s of actual playback around the
            # selected point before returning to low-cost diagnostic chunks.
            if i<hint-6 or i>hint+8:
                return 'fast_seek_duplicate'
        return 'mvtools'

    def check_encode_admission(self, index, source):
        pass

    def enable_raw_input(self, source_width, source_height):
        try:
            total_memory=os.sysconf('SC_PHYS_PAGES')*os.sysconf('SC_PAGE_SIZE')
        except (OSError, ValueError):
            return
        if total_memory>=16*1024**3:
            # Conservative extra two lines for FFmpeg's even-height rounding.
            self.raw_height=2*math.ceil(self.width*source_height/source_width/2)+2

    def run_motion_pipeline(self, work, script, mux_args, decode_args=None):
        procs=[]
        start=time.monotonic()
        try:
            with (work/'decode.log').open('wb') as decode_log, (work/'vspipe.log').open('wb') as vs_log, (work/'mux.log').open('wb') as mux_log:
                def launch(args, **streams):
                    proc=subprocess.Popen(args,**streams)
                    procs.append(proc)
                    self.register(proc)
                    return proc

                decoder=launch(decode_args,stdout=subprocess.PIPE,stderr=decode_log) if decode_args else None
                vsp=launch([self.vspipe,'-c','y4m',str(script),'-'],
                           stdin=decoder.stdout if decoder else subprocess.DEVNULL,
                           stdout=subprocess.PIPE,stderr=vs_log,env=self.env)
                if decoder:
                    decoder.stdout.close()
                mux=launch(mux_args,stdin=vsp.stdout,stdout=mux_log,stderr=mux_log)
                vsp.stdout.close()
                mux_rc=self.wait_for_segment_process(mux,110)
                vs_rc=self.wait_for_segment_process(vsp,12)
                decode_rc=self.wait_for_segment_process(decoder,8) if decoder else 0

            if mux_rc or vs_rc or decode_rc:
                message=' | '.join((work/name).read_text(errors='replace')[-1200:].replace('\n',' ')
                                   for name in ('decode.log','vspipe.log','mux.log'))
                raise RuntimeError(f'Decode={decode_rc}, VSPipe={vs_rc}, FFmpeg={mux_rc}: {message}')
            if decode_args:
                match=re.search(r'MOTION_RAW_INPUT_READY ([0-9.]+)',(work/'vspipe.log').read_text(errors='replace'))
                if match:
                    self.record_work_stage('pipe_decode',max(0,float(match[1])-start))
                    self.record_work_stage('mvtools_h264',max(0,time.monotonic()-float(match[1])))
            else:
                self.record_work_stage('mvtools_h264',time.monotonic()-start)
        finally:
            for proc in reversed(procs):
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
                if proc.stdout:
                    proc.stdout.close()
                self.unregister(proc)

    def motion_mux(self, output, start, length):
        return [self.ffmpeg,'-hide_banner','-nostdin','-y','-v','error',
                '-f','yuv4mpegpipe','-i','pipe:0','-map','0:v:0',
                '-an','-c:v','libx264','-preset','ultrafast','-tune','zerolatency',
                '-crf','25','-pix_fmt','yuv420p','-fps_mode','cfr','-r','60',
                '-g','120','-keyint_min','120','-sc_threshold','0',
                '-frames:v',str(round(length*60)),
                '-output_ts_offset',f'{start:.3f}',
                '-muxdelay','0','-muxpreload','0','-f','mpegts',str(output)]

    def render_pts_segment(self, work, output, start, length):
        # Decode pixels and log their timestamps in the same filter graph.
        # Copy native PTS on the same zero-based clock used by the audio path.
        absolute = self.origin + start
        decode_start = max(0, absolute - 0.28)
        decode_end = absolute + length + 0.12
        filters = (f'trim=start={decode_start:.6f}:end={decode_end:.6f},'
                   f'scale={self.width}:-2:flags=fast_bilinear:out_range=tv,format=yuv420p,'
                   'sidedata=mode=delete,showinfo=checksum=0,setsar=1,settb=1/60,setpts=N')
        decoder = [self.ffmpeg,'-hide_banner','-nostdin','-nostats','-v','info','-debug_ts',
                   '-xerror','-ss',f'{decode_start:.6f}','-copyts','-start_at_zero','-i',str(self.source),
                   '-map','0:v:0','-an','-vf',filters,'-fps_mode','passthrough','-enc_time_base','1:60',
                   '-f','yuv4mpegpipe','-']
        script = work/'motion.vpy'
        script.write_text(
            f'import sys, json, vapoursynth as vs\nsys.path.insert(0, {str(Path(__file__).resolve().parent)!r})\n'
            'from frame_timeline import FLOW_STEPS, decoded_clock, output_plan\n'
            'core=vs.core\ncore.num_threads=min(12,core.num_threads)\ncore.max_cache_size=384\n'
            f'FPS_NUM=60\nFPS_DEN=1\nRAW_INPUT_LIMIT={RAW_LIMIT}\n'
            f'DECODE_LOG={str(work/"decode.log")!r}\nFIRST={round(absolute*60)}\n'
            f'COUNT={round(length*60)}\nFINAL={start+length>=self.duration-0.001!r}\n'
            + RAW_INPUT_SCRIPT + '\n' + RENDER_SCRIPT, encoding='utf-8')
        try:
            self.run_motion_pipeline(work, script, self.motion_mux(output,start,length), decoder)
        except (RuntimeError, subprocess.TimeoutExpired) as error:
            diagnostics=(work/'vspipe.log').read_text(errors='replace')
            if reason:=re.search(r'(timeline_(?:invalid_pts|missing_coverage|unsafe_gap|resource_limit))\b',diagnostics):
                raise TimelineError(reason[1]) from None
            if 'oversized raw clip' in diagnostics:
                raise TimelineError('timeline_resource_limit') from None
            raise error
        for line in (work/'vspipe.log').read_text(errors='replace').splitlines():
            if line.startswith('MOTION_PTS_PLAN '):
                with self.guard:
                    self.pts_counts.update(json.loads(line.partition(' ')[2]))
                    self.pts_counts['segments']+=1
                break

    def process_segment(self,i,source="http"):
        if not 0<=i<self.count:raise ValueError('잘못된 구간')
        mode='mock_duplicate' if self.mock_video else self.preferred_mode(i)
        with self.guard:
            if source=='http': self.requests[i]+=1
            self.request_events.append({'at_s':round(time.monotonic()-self.started,2),
                 'phase':self.phase,'index':i,'mode':mode,'source':source})
        output=self.root/('seg_%05d.ts'%i)
        with self.locks[i]:
            with self.guard:
                old_mode=self.segment_modes.get(i)
                if output.is_file() and (old_mode in ('mvtools','mock_duplicate') or mode=='fast_seek_duplicate'):
                    self.cache_hits+=1
                    self.lru.pop(i,None)
                    self.lru[i]=time.monotonic()
                    return output
            if self.stop.is_set():raise RuntimeError('실험 종료 중')
            with self.sem:
                if self.stop.is_set():raise RuntimeError('실험 종료 중')
                self.check_segment_request()
                self.check_encode_admission(i, source)
                with self.guard:
                    if self.total_encodes>=self.budget:
                        self.budget_exceeded+=1
                        raise RuntimeError('안전 처리 상한 %d개 도달 — 실험 종료 후 로그 확인' % self.budget)
                    self.total_encodes+=1
                    if i in self.seen_generated:self.re_encodes+=1
                    if old_mode=='fast_seek_duplicate' and mode=='mvtools':self.upgrades+=1
                start_rel=i*SEGMENT_SECONDS
                abs_start=self.origin+start_rel
                length=min(SEGMENT_SECONDS,self.duration-start_rel)
                preroll=min(1.0,abs_start)
                work=Path(tempfile.mkdtemp(prefix='seg%03d-'%i,dir=self.root))
                errlog=work/'ffmpeg.log'
                t0=time.monotonic()
                try:
                    tmp=work/'out.ts'
                    if mode in ('fast_seek_duplicate','mock_duplicate'):
                        # Only for deliberately selected seek diagnostic or labeled synthetic smoke test. Produces
                        # source-duplicate 60fps; NEVER claim this is interpolation.
                        vf=f'scale={self.width}:-2:flags=fast_bilinear,fps=60,format=yuv420p'
                        if self.fast_marker:
                            # Pure FFmpeg filters (no font / drawtext dependency): a
                            # magenta F-shaped stamp on every duplicated-frame segment.
                            # Never applied to actual MVTools interpolation.
                            vf+=(',drawbox=x=12:y=12:w=80:h=91:color=black@0.88:t=fill'
                                 ',drawbox=x=23:y=23:w=11:h=68:color=magenta:t=fill'
                                 ',drawbox=x=23:y=23:w=55:h=11:color=magenta:t=fill'
                                 ',drawbox=x=23:y=51:w=45:h=11:color=magenta:t=fill')
                        cmd=[self.ffmpeg,'-hide_banner','-nostdin','-y','-v','error',
                             '-ss',f'{abs_start:.5f}','-i',str(self.source),
                             '-t',f'{length:.5f}','-map','0:v:0','-an',
                             '-vf',vf,
                             '-c:v','libx264','-preset','ultrafast','-tune','zerolatency',
                             '-crf','25','-pix_fmt','yuv420p',
                             '-g','120','-keyint_min','120','-sc_threshold','0',
                             '-frames:v',str(round(length*60)),
                             '-output_ts_offset',f'{start_rel:.3f}',
                             '-muxdelay','0','-muxpreload','0','-f','mpegts',str(tmp)]
                        self.run(cmd,errlog,timeout=90)
                    elif self.pts_video:
                        self.render_pts_segment(work,tmp,start_rel,length)
                    else:
                        decode_start=abs_start-preroll
                        decode_length=length+preroll+1.0
                        clip=work/'source.ffv1.mkv'
                        filters=f'scale={self.width}:-2:flags=fast_bilinear,format=yuv420p'
                        if self.verify_cfr:
                            filters='showinfo=checksum=0,'+filters
                        trace=['-v','info','-debug_ts'] if self.verify_cfr else ['-v','error']
                        pre=[self.ffmpeg,'-hide_banner','-nostdin','-nostats','-y',*trace,
                             '-ss',f'{decode_start:.5f}','-i',str(self.source),
                             '-t',f'{decode_length:.5f}','-map','0:v:0','-an',
                             '-vf',filters,
                             '-r',str(self.fps),'-fps_mode','cfr']
                        script=work/'motion.vpy'
                        prefix=(f'FPS_NUM={self.fps.numerator}\nFPS_DEN={self.fps.denominator}\n'
                                f'PRE_ROLL={preroll!r}\nDURATION={length!r}\n')
                        ff=self.motion_mux(tmp,start_rel,length)
                        raw_height=self.raw_height
                        expected=(math.ceil(decode_length*float(self.fps))+2)*self.width*(raw_height or 0)*3//2
                        raw_ready=False
                        if raw_height and expected<=RAW_INPUT_LIMIT and self.raw_slot.acquire(blocking=False):
                            try:
                                script.write_text(prefix+f'RAW_INPUT_LIMIT={RAW_INPUT_LIMIT}\n'+RAW_VIRTUAL_SCRIPT,
                                                  encoding='utf-8')
                                self.run_motion_pipeline(work,script,ff,[*pre,'-f','yuv4mpegpipe','-'])
                                raw_ready=tmp.is_file() and tmp.stat().st_size>=512
                            except (OSError, RuntimeError, subprocess.TimeoutExpired):
                                if self.stop.is_set():
                                    raise
                                self.raw_height=None
                                self.record_work_stage('raw_fallback',0)
                            finally:
                                self.raw_slot.release()
                        if not raw_ready:
                            tmp.unlink(missing_ok=True)
                            prep_started=time.monotonic()
                            self.run([*pre,'-c:v','ffv1',str(clip)],errlog,timeout=80)
                            self.record_work_stage('decode_intermediate',time.monotonic()-prep_started)
                            script.write_text(f'SOURCE={str(clip)!r}\n'+prefix+VIRTUAL_SCRIPT,encoding='utf-8')
                            self.run_motion_pipeline(work,script,ff)
                        if self.verify_cfr:
                            clock=decoded_clock(work/'decode.log' if raw_ready else errlog,require_packets=True)
                            if not constant_spacing(*clock,self.fps):
                                tmp.unlink(missing_ok=True)
                                self.render_pts_segment(work,tmp,start_rel,length)
                    if not tmp.is_file() or tmp.stat().st_size<512:
                        raise RuntimeError('인코딩 구간 파일이 비어 있습니다')
                    with self.guard:
                        old_size=output.stat().st_size if output.is_file() else 0
                        tmp.replace(output)
                        sec=time.monotonic()-t0
                        new_size=output.stat().st_size
                        self.generated[i]={'seconds':round(sec,3),'bytes':new_size,'mode':mode}
                        self.segment_modes[i]=mode
                        self.seen_generated.add(i)
                        if mode=='mvtools':self.mvtools_indices.add(i)
                        else:self.fast_encodes+=1;self.fast_indices.add(i)
                        self.times.append(sec)
                        self.cache_bytes+=new_size-old_size
                        self.peak_cache_bytes=max(self.peak_cache_bytes,self.cache_bytes)
                        self.lru.pop(i,None)
                        self.lru[i]=time.monotonic()
                        while self.cache_bytes>self.cache_limit and len(self.lru)>1:
                            victim=next(iter(self.lru))
                            if victim==i:break
                            self.lru.pop(victim,None)
                            victim_path=self.root/('seg_%05d.ts'%victim)
                            try:
                                size_old=victim_path.stat().st_size
                                victim_path.unlink()
                                self.cache_bytes-=size_old
                                self.evictions+=1
                                self.segment_modes.pop(victim,None)
                            except FileNotFoundError:pass
                    print('[%s] %s ~ %s / #%d / %.2fs (%.2fx) / %.2f MB'%(
                        'MVTools' if mode=='mvtools' else ('MOCK(복제)' if mode=='mock_duplicate' else 'FAST-SEEK(복제)'),
                        stamp(start_rel),stamp(start_rel+length),i,sec,length/max(0.001,sec),new_size/1e6),flush=True)
                    return output
                except SegmentRequestCancelled:
                    raise
                except Exception as exc:
                    if not self.stop.is_set():
                        with self.guard:self.failures[i]=str(exc)
                        print('[오류] 구간 #%d (%s): %s'%(i,stamp(start_rel),exc),flush=True)
                    raise
                finally:
                    shutil.rmtree(work,ignore_errors=True)

    def close(self):
        self.stop.set()
        with self.guard:procs=list(self.active)
        for p in procs:
            with contextlib.suppress(Exception):p.terminate()
        for p in procs:
            with contextlib.suppress(Exception):p.wait(timeout=4)
            if p.poll() is None:
                with contextlib.suppress(Exception):p.kill()

    def snapshot(self):
        with self.guard:
            return {'total_segments':self.count,'requested_unique':len(self.requests),
                    'requested_total':sum(self.requests.values()),
                    'generated_unique':len(self.seen_generated),
                    'total_encodes':self.total_encodes,'re_encodes':self.re_encodes,
                    'cache_hits':self.cache_hits,'evictions':self.evictions,
                    'cache_limit_mib':round(self.cache_limit/1048576,1),
                    'cache_size_mib':round(self.cache_bytes/1048576,2),
                    'peak_cache_mib':round(self.peak_cache_bytes/1048576,2),
                    'safety_budget':self.budget,'budget_exceeded':self.budget_exceeded,
                    'failed_count':len(self.failures),'failed_segments':self.failures.copy(),
                    'recent_generated_indices':list(self.lru)[-15:],
                    'average_generate_s':round(sum(self.times)/len(self.times),3) if self.times else None,
                    'min_speed_x':round(min(SEGMENT_SECONDS/x for x in self.times),2) if self.times else None,
                    'slow_segments':sum(x>SEGMENT_SECONDS for x in self.times),
                    'fast_seek_encodes':self.fast_encodes,
                    'fast_seek_indices':sorted(self.fast_indices),
                    'mvtools_indices_count':len(self.mvtools_indices),
                    'pts_timeline':dict(self.pts_counts),
                    'fast_to_mvtools_upgrades':self.upgrades,
                    'seek_strategy':self.seek_strategy,
                    'phase':self.phase,
                    'seek_target_segment':self.seek_hint,
                    'recent_http_requests':list(self.request_events)[-35:],
                    'recent_http_responses':list(self.http_responses)[-35:]}

class Handler(http.server.BaseHTTPRequestHandler):
    server_version='IINA-Motion-Exp2D/0.1'
    def do_HEAD(self):
        path=urllib.parse.urlsplit(self.path).path
        if path in ('/master.m3u8','/video.m3u8','/audio.m3u8'):
            self.send_response(200)
            self.send_header('Content-Type','application/vnd.apple.mpegurl')
            self.end_headers()
        else:self.send_error(404)
    def do_GET(self):
        path=urllib.parse.urlsplit(self.path).path
        c=self.server.engine
        if path=='/master.m3u8':
            return self.respond(self.server.master,'application/vnd.apple.mpegurl')
        if path=='/video.m3u8':
            return self.respond(c.playlist(),'application/vnd.apple.mpegurl')
        if path=='/audio.m3u8' and self.server.has_audio:
            return self.respond(self.server.audio_playlist,'application/vnd.apple.mpegurl')
        if path=='/status':
            data=c.snapshot()
            data.update({'audio_strategy':self.server.audio_strategy,
                         'audio':self.server.audio_manager.snapshot() if self.server.audio_manager else None})
            return self.respond(json.dumps(data,ensure_ascii=False).encode(),'application/json')
        m_audio=re.fullmatch(r'/audio_(\d{5})\.ts',path)
        if m_audio and self.server.has_audio:
            # Only fixed 5-digit index; no arbitrary paths are served.
            try:
                p=self.server.audio_manager.get(int(m_audio.group(1)))
                return self.respond(p.read_bytes(),'video/mp2t')
            except (BrokenPipeError,ConnectionResetError):return
            except (ValueError,IndexError):
                self.send_error(404);return
            except Exception as exc:
                print('[AUDIO HTTP ERROR]',str(exc),flush=True)
                with contextlib.suppress(BrokenPipeError,ConnectionResetError):
                    self.send_error(503,'Audio segment unavailable; see experiment log')
                return
        m=re.fullmatch(r'/seg_(\d{5})\.ts',path)
        if not m or int(m.group(1))>=c.count:
            self.send_error(404);return
        try:
            idx=int(m.group(1));data=None
            requested_at=time.monotonic()
            # The encode engine uses an LRU. Another request can evict this segment
            # between process_segment() returning and read_bytes(); retry once.
            for attempt in range(2):
                f=c.process_segment(idx)
                with c.guard:
                    try:data=f.read_bytes()
                    except FileNotFoundError:data=None
                if data is not None:break
            if data is None:raise RuntimeError('캐시 교체 중 재시도 실패')
            with c.guard:
                c.http_responses.append({'index':idx,'phase':c.phase,
                    'wait_s':round(time.monotonic()-requested_at,3),
                    'at_s':round(time.monotonic()-c.started,2)})
            self.respond(data,'video/mp2t')
        except (BrokenPipeError,ConnectionResetError):pass
        except Exception as exc:
            with contextlib.suppress(BrokenPipeError,ConnectionResetError):
                self.send_error(503,'Video segment unavailable; see experiment log')
    def respond(self,data,ctype):
        self.send_response(200);self.send_header('Content-Type',ctype)
        self.send_header('Content-Length',str(len(data)))
        self.send_header('Cache-Control','no-store');self.end_headers()
        with contextlib.suppress(BrokenPipeError,ConnectionResetError):self.wfile.write(data)
    def log_message(self,fmt,*args):pass

def manual_step(what,engine):
    try:input('\n▶ '+what+' / 확인했다면 Return... ')
    except EOFError:print('[안내] 터미널 입력 없음')
    print('[측정]',json.dumps(engine.snapshot(),ensure_ascii=False),flush=True)

def check_stream(ffprobe, segment_path, require_audio):
    meta=subprocess.run([ffprobe,'-v','error','-show_entries',
        'stream=codec_type,avg_frame_rate,width,height','-of','json',str(segment_path)],
        capture_output=True,text=True,timeout=30)
    if meta.returncode:
        raise RuntimeError('미디어 검사 실패: '+meta.stderr[-400:])
    streams=json.loads(meta.stdout).get('streams',[])
    v=next((x for x in streams if x.get('codec_type')=='video'),None)
    if not v or Fraction(v.get('avg_frame_rate','0/1'))!=Fraction(60,1):
        raise RuntimeError('60fps 영상 트랙 검증 실패')
    if require_audio and not any(x.get('codec_type')=='audio' for x in streams):
        raise RuntimeError('오디오 트랙 검증 실패')
    return v

class AudioWindowManager:
    """Lazy audio-only 32s encoding windows with a 4s warmup overlap.

    All 4s segments inside a window share ONE AAC encoder context.  Adjacent
    windows are independent encoders; the warmup removes their first frame
    (encoder priming) at the boundary, though sample-perfect gaplessness
    across window boundaries remains UNPROVEN on macOS/IINA.
    """
    def __init__(self, source, root, ffmpeg, ffprobe, duration):
        self.source=source;self.root=root;self.ffmpeg=ffmpeg;self.ffprobe=ffprobe
        self.duration=duration
        self.count=math.ceil(duration/SEGMENT_SECONDS)
        self.per_window=AUDIO_WINDOW_SECONDS//SEGMENT_SECONDS
        self.locks={};self.lock=threading.Lock()
        self.requests=0;self.windows=set();self.total_generate_s=0.0
        self.pts_audit={};self.errors={};self.start=time.monotonic()

    def playlist(self):
        lines=['#EXTM3U','#EXT-X-VERSION:3','#EXT-X-TARGETDURATION:4',
               '#EXT-X-MEDIA-SEQUENCE:0','#EXT-X-PLAYLIST-TYPE:VOD',
               '#EXT-X-INDEPENDENT-SEGMENTS']
        for i in range(self.count):
            # A new AAC encoder / MPEG-TS muxer starts at each 32s window.
            if i and i % self.per_window==0:lines.append('#EXT-X-DISCONTINUITY')
            seconds=min(SEGMENT_SECONDS,self.duration-i*SEGMENT_SECONDS)
            lines += ['#EXTINF:%.3f,'%seconds,'audio_%05d.ts'%i]
        lines.append('#EXT-X-ENDLIST')
        return ('\n'.join(lines)+'\n').encode()

    def get(self,index):
        if not 0<=index<self.count:raise IndexError(index)
        window=index//self.per_window
        with self.lock:
            self.requests+=1
            if window not in self.locks:self.locks[window]=threading.Lock()
            lock=self.locks[window]
        with lock:
            path=self.root/('audio_%05d.ts'%index)
            if path.is_file():return path
            self.create_window(window)
            if not path.is_file():raise RuntimeError('Audio window did not contain requested segment')
            return path

    def create_window(self, window):
        begin=window*AUDIO_WINDOW_SECONDS
        end=min(self.duration,begin+AUDIO_WINDOW_SECONDS)
        preroll=SEGMENT_SECONDS if begin>=SEGMENT_SECONDS else 0
        decode_start=begin-preroll
        length=end-decode_start
        temp=Path(tempfile.mkdtemp(prefix='audio-window-%03d-'%window,dir=self.root))
        t0=time.monotonic()
        try:
            # AAC 48kHz uses 1024-sample packets, so its first packet has
            # encoder delay.  Pre-roll 4s for windows >0; discard that first
            # HLS fragment, and keep subsequent packets from a warm encoder.
            # A 1-frame timestamp compensation yields ~0..11ms start skew.
            offset=decode_start+(1024/48000 if begin else 0)
            cmd=[self.ffmpeg,'-hide_banner','-nostdin','-y','-v','error',
                '-ss',f'{decode_start:.6f}','-i',str(self.source),
                '-map','0:a:0','-vn',
                '-af',f'aresample=async=1:first_pts=0,apad,atrim=duration={length:.6f},asetpts=PTS-STARTPTS',
                '-ar','48000','-ac','2','-c:a','aac','-b:a','160k',
                '-muxdelay','0','-muxpreload','0',
                '-output_ts_offset',f'{offset:.6f}',
                '-f','hls','-hls_time',str(SEGMENT_SECONDS),'-hls_list_size','0',
                '-hls_playlist_type','vod','-hls_segment_type','mpegts',
                '-hls_segment_filename',str(temp/'part_%03d.ts'),str(temp/'audio.m3u8')]
            proc=subprocess.run(cmd,capture_output=True,text=True,timeout=90)
            if proc.returncode or not (temp/'audio.m3u8').is_file():
                raise RuntimeError('Audio window ffmpeg failed: '+proc.stderr[-550:])
            names=[ln.strip() for ln in (temp/'audio.m3u8').read_text().splitlines()
                   if ln.strip().startswith('part_') and ln.strip().endswith('.ts')]
            count=math.ceil((end-begin)/SEGMENT_SECONDS)
            if len(names)<count+(1 if preroll else 0):
                raise RuntimeError('Audio HLS fragment count shortage: '+str(len(names)))
            # Do not append AAC's ~21ms encoder trailing fragment; the exact
            # HLS count is determined by the global 4s timeline.
            first=1 if preroll else 0
            staged=[]
            for k in range(count):
                global_index=window*self.per_window+k
                src=temp/names[first+k]
                start=get_stream_start(self.ffprobe,src,'a:0')
                expected=global_index*SEGMENT_SECONDS
                if start is None or abs(start-expected)>0.065:
                    raise RuntimeError('Audio PTS mismatch: segment %d start %.3f expected %.3f'%(global_index,start or -999,expected))
                staged.append((global_index,src,start-expected))
            # Only publish the window when every fragment passed the PTS audit.
            with self.lock:
                for global_index,src,delta in staged:
                    dest=self.root/('audio_%05d.ts'%global_index)
                    src.replace(dest)
                    if global_index in (0,int(self.count*.5),int(self.count*.7)) or global_index % self.per_window==0:
                        self.pts_audit[global_index]=round(delta,5)
                self.windows.add(window)
                self.total_generate_s+=time.monotonic()-t0
            print('[AUDIO WINDOW] %.0fs ~ %.0fs / %d segments / %.2fs / PTS first %+0.4fs'%(
                begin,end,len(staged),time.monotonic()-t0,staged[0][2]),flush=True)
        except Exception as exc:
            with self.lock:self.errors[window]=str(exc)
            print('[AUDIO WINDOW ERROR] #',window,str(exc),flush=True)
            raise
        finally:
            shutil.rmtree(temp,ignore_errors=True)

    def snapshot(self):
        with self.lock:
            return {'strategy':'lazy continuous AAC in 32s windows (4s warmup at boundary)',
                    'audio_requests':self.requests,'windows_generated':len(self.windows),
                    'window_indices':sorted(self.windows),'elapsed_encode_s':round(self.total_generate_s,2),
                    'pts_audit':dict(self.pts_audit),'errors':dict(self.errors),
                    'window_boundary_gapless_proven':False}


def get_stream_start(ffprobe,path,kind,timeout=25):
    cmd=[ffprobe,'-v','error','-select_streams',kind,'-show_entries',
         'stream=start_time','-of','json',str(path)]
    r=subprocess.run(cmd,capture_output=True,text=True,timeout=timeout)
    if r.returncode:return None
    try:return float(json.loads(r.stdout)['streams'][0]['start_time'])
    except (ValueError,KeyError,IndexError,TypeError):return None


def make_master(has_audio):
    if has_audio:
        return ('#EXTM3U\n#EXT-X-VERSION:3\n'
            '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="continuous",NAME="Continuous AAC",'
            'DEFAULT=YES,AUTOSELECT=YES,LANGUAGE="und",URI="audio.m3u8"\n'
            '#EXT-X-STREAM-INF:BANDWIDTH=15000000,RESOLUTION=1920x1080,'
            'FRAME-RATE=60.000,CODECS="avc1.42e028,mp4a.40.2",AUDIO="continuous"\n'
            'video.m3u8\n').encode()
    return ('#EXTM3U\n#EXT-X-VERSION:3\n'
        '#EXT-X-STREAM-INF:BANDWIDTH=15000000,RESOLUTION=1920x1080,'
        'FRAME-RATE=60.000,CODECS="avc1.42e028"\nvideo.m3u8\n').encode()


def do_long(source,duration,ffmpeg,ffprobe,vspipe,env,fps,audio,
            cache_mib,budget,no_open,output_dir,smoke=False,mock_video=False,window_seconds=300):
    win=math.floor(min(duration-0.5,MAX_WINDOW,window_seconds))
    if win<120:raise RuntimeError('2D 장편 모드는 2분 이상 원본이 필요해요.')
    print('\n=== 실험 2D R3: 필요할 때 32초 오디오 생성 + 1080p 구간 보간 ===')
    print('전체 표시 길이:',stamp(win),' / 기본 5분부터 검증, 선택 확장 최대 45분')
    print('1080p SDR/60fps MVTools; 4초 비디오 HLS; 오디오 32초 연속 AAC 창')
    print('70% 탐색: 목표 근처는 MVTools, 플레이어의 먼 선행 요청은 프레임 복제(진단용)')
    print('주의: 위치 자동 전달 없음. 처음 96초/안내 탐색점 주변만 MVTools 우선, 그 외는 복제 진단 구간.')
    print('캐시 %d MiB / 비디오 생성 횟수 최대 %d회'%(cache_mib,budget),flush=True)
    output_dir.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='iina-motion-2d-r3-') as tmp:
        root=Path(tmp)
        c=SegmentEngine(source,root,ffmpeg,ffprobe,vspipe,env,fps,0,win,False,
                        width=1920,cache_mib=cache_mib,budget=budget,
                        seek_strategy='fast',mock_video=mock_video)
        audio_manager=AudioWindowManager(source,root,ffmpeg,ffprobe,win) if audio else None
        srv=http.server.ThreadingHTTPServer(('127.0.0.1',0),Handler)
        srv.engine=c;srv.daemon_threads=True
        srv.master=make_master(audio)
        srv.has_audio=audio;srv.audio_playlist=audio_manager.playlist() if audio_manager else b''
        srv.audio_manager=audio_manager
        srv.audio_strategy='lazy AAC 32s windows, video separate' if audio else 'no source audio'
        th=threading.Thread(target=srv.serve_forever,daemon=True);th.start()
        url='http://127.0.0.1:%d/master.m3u8'%srv.server_address[1]
        measures=[];av_delta=None;begin=time.monotonic()
        def mark(label):
            ss=c.snapshot();ss['phase']=label;ss['elapsed_s']=round(time.monotonic()-c.started,1)
            ss['audio']=audio_manager.snapshot() if audio_manager else None
            measures.append(ss)
            print('[측정]',label,'영상 생성',ss['total_encodes'],'안전 상한 초과',ss['budget_exceeded'],
                  '오디오 창',ss['audio']['windows_generated'] if audio_manager else 0,
                  '캐시',ss['cache_size_mib'],'MiB',flush=True)
        try:
            print('[1/3] 첫 영상·오디오 구간 주문 생성과 타임스탬프 검사...')
            with urllib.request.urlopen(url,timeout=8) as r: master=r.read()
            with urllib.request.urlopen(url.replace('master.m3u8','video.m3u8'),timeout=8) as r: video_manifest=r.read()
            if b'#EXT-X-STREAM-INF' not in master or video_manifest.count(b'#EXTINF:')!=c.count:
                raise RuntimeError('HLS 매니페스트 검사 실패')
            if audio:
                with urllib.request.urlopen(url.replace('master.m3u8','audio.m3u8'),timeout=8) as r: am=r.read()
                if am.count(b'#EXTINF:')!=c.count:raise RuntimeError('오디오 HLS 매니페스트 검사 실패')
            # Generate audio before video, but ONLY the initial 32 seconds.
            if audio:
                with urllib.request.urlopen(url.replace('master.m3u8','audio_00000.ts'),timeout=90) as r:
                    if r.read(1)!=b'\x47':raise RuntimeError('첫 AAC TS 검사 실패')
            with urllib.request.urlopen(url.replace('master.m3u8','seg_00000.ts'),timeout=145) as r:
                if r.read(1)!=b'\x47':raise RuntimeError('첫 비디오 TS 검사 실패')
            v=check_stream(ffprobe,c.root/'seg_00000.ts',False)
            if int(v.get('width') or 0)!=1920 or int(v.get('height') or 0)!=1080:
                raise RuntimeError('1080p/60fps 비디오 검사 실패')
            if audio:
                vst=get_stream_start(ffprobe,c.root/'seg_00000.ts','v:0')
                ast=get_stream_start(ffprobe,c.root/'audio_00000.ts','a:0')
                if vst is None or ast is None:raise RuntimeError('첫 A/V PTS 검사 실패')
                av_delta=round(ast-vst,4)
                print('[SYNC] 첫 A/V PTS: %+0.4fs'%av_delta,flush=True)
                if abs(av_delta)>0.065:raise RuntimeError('첫 A/V 타임스탬프 차이 >65ms')
            mark('초기 준비')
            initial_prepare=round(time.monotonic()-begin,2)
            print('[STARTUP] 첫 구간 준비:',initial_prepare,'초 (기존 45분 사전 오디오 인코딩 없음)',flush=True)
            if smoke:
                target=int(win*.7//SEGMENT_SECONDS)
                c.set_phase('70% 탐색',int(win*.7))
                # Aim to verify remote fragments without queueing a full film.
                with urllib.request.urlopen(url.replace('master.m3u8',f'audio_{target:05d}.ts'),timeout=90) as r:
                    if r.read(1)!=b'\x47':raise RuntimeError('원거리 오디오 TS 검사 실패')
                with urllib.request.urlopen(url.replace('master.m3u8',f'seg_{target:05d}.ts'),timeout=145) as r:
                    if r.read(1)!=b'\x47':raise RuntimeError('원거리 비디오 TS 검사 실패')
                if audio:
                    ast=get_stream_start(ffprobe,c.root/('audio_%05d.ts'%target),'a:0')
                    vst=get_stream_start(ffprobe,c.root/('seg_%05d.ts'%target),'v:0')
                    delta=ast-vst
                    print('[SEEK SYNC] target segment # %d A/V delta %+.4fs'%(target,delta),flush=True)
                    if abs(delta)>0.065:raise RuntimeError('원거리 A/V PTS >65ms')
                mark('70% 원거리 구간 검사')
                print('[SMOKE OK] 부분 오디오 창 + 원거리 영상 PTS 점검 통과',flush=True)
            else:
                print('[2/3] 순정 IINA 재생 URL:',url)
                if platform.system()=='Darwin':
                    subprocess.run(['pbcopy'],input=url,text=True,capture_output=True)
                    if not no_open and Path('/Applications/IINA.app').is_dir():
                        r=subprocess.run(['open','-a','/Applications/IINA.app',url],capture_output=True,text=True)
                        print('[IINA 자동 열기]', '요청됨' if r.returncode==0 else '수동 열기 필요')
                    print('수동: IINA → 파일 → URL 열기 → ⌘V')
                c.set_phase('처음 재생',0)
                manual_step('처음 10~20초 영상·음성·중간 끊김 확인',c);mark('처음 재생')
                seek_seconds=int(win*.70)
                c.set_phase('70% 탐색',seek_seconds)
                target=min(c.count-1,int(seek_seconds//SEGMENT_SECONDS))
                print(f'[SEEK] 70% 목표 영상 #{target} 실제 MVTools 준비',flush=True)
                c.process_segment(target,source='prewarm')
                # Audio prewarm is deliberately optional: one HLS request can
                # prepare the corresponding 32s AAC window on demand.
                manual_step(f'{stamp(seek_seconds)} (70%) 지점 탐색, 로딩·싱크 확인',c);mark('먼 위치 탐색')
                c.set_phase('00:30 복귀',30)
                c.process_segment(30//SEGMENT_SECONDS,source='prewarm')
                manual_step('00:30 복귀, 음성·영상 확인',c);mark('되돌아가기')
                c.set_phase('복귀 지점 연속 재생',30)
                manual_step('4초/32초 경계 오디오, 일시정지·재개, 모니터 이동 확인',c);mark('종료')
            snap=c.snapshot();target=int(win*.7//SEGMENT_SECONDS)
            with c.guard:around=sorted(i for i in c.requests if abs(i-target)<=2)
            result={'experiment':'2D R3.1','mode':'1080p_lazy_audio_window',
                    'simulated_video':bool(mock_video),'duration_s':win,
                    'output_fps':60,'video_width':1920,
                    'audio_strategy':srv.audio_strategy,
                    'first_audio_video_pts_delta_s':av_delta,
                    'initial_prepare_s':initial_prepare,
                    'audio':audio_manager.snapshot() if audio_manager else None,
                    'seek_target_seconds':int(win*.7),'seek_target_requested':bool(around),
                    'seek_nearby_video_segments':around,
                    'phases':measures,'final':snap}
            (output_dir/'2D_R3_측정결과.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
            print('[결과 저장]',output_dir/'2D_R3_측정결과.json')
            print('[주의] AAC 창 경계 00:32/01:04 등은 이 테스트에서 사용자가 직접 청감 확인해야 합니다.',flush=True)
            print('[주의] 실제 IINA 재생 위치 자동 추적·완전한 불필요 요청 억제는 구현 전입니다.',flush=True)
            if smoke:print('[SMOKE TEST RESULT] fake video frames; NOT real MVTools performance.',flush=True)
            return 0
        finally:
            c.close();srv.shutdown();srv.server_close();th.join(timeout=2)
            print('[정리 완료] 임시 파일/로컬 서버 종료. IINA.app과 원본 변경 없음.',flush=True)


def main():
    ap=argparse.ArgumentParser(description='IINA Motion 2D R3: on-demand 32s AAC windows and guided MVTools HLS')
    ap.add_argument('--input',type=Path,help='input file; omit to choose via macOS picker')
    ap.add_argument('--cache-mib',type=int,default=256)
    ap.add_argument('--window-seconds',type=int,default=300,help='Test window 120..2700 seconds; default 300, optional long test 2700')
    ap.add_argument('--budget',type=int,default=800,help='Safety cap of video encodes; >=150, use no longer 120')
    ap.add_argument('--output-dir',type=Path)
    ap.add_argument('--no-open',action='store_true')
    ap.add_argument('--smoke',action='store_true')
    ap.add_argument('--mock-video',action='store_true',help='Diagnostics only: generated video uses duplicated frames, never MVTools')
    ns=ap.parse_args()
    if not 120<=ns.window_seconds<=2700:raise RuntimeError('시험 구간은 120~2700초 사이로 설정해 주세요.')
    if not 64<=ns.cache_mib<=1024:raise RuntimeError('캐시는 64~1024 MiB 사이로 설정해 주세요.')
    if not 150<=ns.budget<=2000:raise RuntimeError('인코딩 상한은 150~2000 사이로 설정해 주세요.')
    print('=== IINA Motion 실험 2D R3.1: 짧은 오디오 창 + MVTools 장편 실험 ===')
    print('IINA.app·플러그인·설정 무수정 / 원본은 읽기 전용 / 127.0.0.1만 사용')
    ffmpeg,ffprobe,vspipe=(found(n) for n in ('ffmpeg','ffprobe','vspipe'))
    if not ffmpeg or not ffprobe or (not vspipe and not ns.mock_video):
        raise RuntimeError('ffmpeg, ffprobe, vspipe가 필요합니다. 기존 2C 성공 환경을 확인하세요.')
    source=ns.input or (choose() if platform.system()=='Darwin' else None)
    if source is None:
        print('[중단] 파일 선택 취소');return 0
    if not source.is_file():raise RuntimeError('파일을 읽지 못했습니다. NAS 마운트를 확인하세요.')
    duration,fps,v,audio=analyze(ffprobe,source)
    if not (duration>=120 and 0<fps<45):raise RuntimeError('2분 이상, 45fps 미만의 영상을 선택해 주세요.')
    if v['codec_name']!='h264' or v.get('color_transfer') in ('smpte2084','arib-std-b67') or '10' in (v.get('pix_fmt') or ''):
        raise RuntimeError('2D는 H.264 SDR 8-bit만 지원합니다. HEVC/HDR는 추후 확장합니다.')
    if int(v.get('width') or 0)<1920 or int(v.get('height') or 0)<1080:
        raise RuntimeError('2D 1080p 실험은 1920×1080 이상의 원본만 선택해 주세요.')
    output_dir=ns.output_dir or Path(__file__).resolve().parent/'2D_R3_결과'
    output_dir.mkdir(parents=True,exist_ok=True)
    env=ffms_env()
    print('원본:',v['codec_name'],v.get('width'),'x',v.get('height'),'/ %.3f fps'%float(fps),'/ 오디오:',audio,flush=True)
    return do_long(source,duration,ffmpeg,ffprobe,vspipe,env,fps,audio,
                   ns.cache_mib,ns.budget,ns.no_open,output_dir,ns.smoke,ns.mock_video,ns.window_seconds)

if __name__=='__main__':
    try:sys.exit(main())
    except KeyboardInterrupt:print('\n[사용자 종료]');sys.exit(130)
    except Exception as e:
        import traceback
        traceback.print_exc()
        print('\n[오류]',str(e),file=sys.stderr,flush=True)
        sys.exit(1)
