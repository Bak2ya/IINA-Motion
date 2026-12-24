#!/usr/bin/env python3
"""MVTools segment generation and local stream handling."""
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
from resource_budget import LEGACY_RAW_LIMIT, ResourceBusy, cfr_payload_bound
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

STREAM_INPUT = """import ctypes
import sys
import time
data=sys.stdin.buffer
header=data.readline(512).split()
# These 8-bit planar variants share the same byte layout. Siting is carried
# separately to the encoder; copying the planes does not shift chroma samples.
if (not header or header[0]!=b'YUV4MPEG2' or not {b'C420jpeg',b'C420mpeg2',b'C420paldv'}.intersection(header)
        or (b'XCOLORRANGE=FULL' in header) != globals().get('SOURCE_FULL_RANGE', False)):
    raise RuntimeError('Unexpected raw YUV420 header')
fields={part[:1]:part[1:] for part in header[1:]}
w=int(fields[b'W'])
h=int(fields[b'H'])
if w<2 or h<2 or w%2 or h%2:
    raise RuntimeError('Invalid source dimensions')
size=w*h*3//2
import threading
lock=threading.RLock()
complete=False
frames=[]
# The six-frame handles are on the common 24/60 grid.
count=round((PRE_ROLL+DURATION+0.25)*24)
if count<1 or size*count>RAW_INPUT_LIMIT:
    raise RuntimeError('oversized raw clip')
def receive(n):
    with lock:
        while len(frames)<=n:
            if data.readline(512)!=b'FRAME\\n':raise RuntimeError('Missing frame')
            buf=data.read(size)
            if len(buf)!=size:raise RuntimeError('Incomplete raw frame')
            frames.append(buf)
def finish():
    global complete
    with lock:
        if complete:return
        drain()
        complete=True
def drain():
    receive(count-1)
    if data.read(1):raise RuntimeError('excess raw data')
    print('MOTION_RAW_INPUT_READY',time.monotonic(),len(frames)*size,file=sys.stderr,flush=True)
source=core.std.BlankClip(width=w,height=h,format=vs.YUV420P8,
                         length=count,fpsnum=FPS_NUM,fpsden=FPS_DEN)
def select_frame(n,f):
    receive(n)
    if n>=count-8:finish()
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
PLUS_MOTION = """core.num_threads=min(14 if w==2560 else 12,core.num_threads)
core.max_cache_size=2560 if w==2560 else 2048
sup=core.mv.Super(source,pel=2,sharp=1)
bw=core.mv.Analyse(sup,isb=True,blksize=16,overlap=4,search=3,searchparam=2,pelsearch=2,chroma=True,truemotion=False)
fw=core.mv.Analyse(sup,isb=False,blksize=16,overlap=4,search=3,searchparam=2,pelsearch=2,chroma=True,truemotion=False)
flow=core.mv.FlowFPS(source,sup,bw,fw,num=60,den=1,blend=False,mask=2,ml=100)
"""
RAW_INPUT_LIMIT = LEGACY_RAW_LIMIT
RAW_INPUT_SCRIPT = """import ctypes
import sys
import time
data=sys.stdin.buffer
header=data.readline(512).split()
# These 8-bit planar variants share the same byte layout. Siting is carried
# separately to the encoder; copying the planes does not shift chroma samples.
if (not header or header[0]!=b'YUV4MPEG2' or not {b'C420jpeg',b'C420mpeg2',b'C420paldv'}.intersection(header)
        or (b'XCOLORRANGE=FULL' in header) != globals().get('SOURCE_FULL_RANGE', False)):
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
print('MOTION_RAW_INPUT_READY',time.monotonic(),len(frames)*size,file=sys.stderr,flush=True)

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
CFR_OWNED_INPUT_SCRIPT = """# Embedded into a bounded worker. FFmpeg writes planar, little-endian Y4M.
import ctypes
import sys
import time

data = sys.stdin.buffer
header = data.readline(512).split()
tags = {part[:1]: part[1:] for part in header[1:]}
expected = b'420p10'
w, h = int(tags[b'W']), int(tags[b'H'])
if (header[0] != b'YUV4MPEG2' or tags[b'C'] != expected or
        (w, h) != EXPECTED_SHAPE or (b'XCOLORRANGE=FULL' in header) != SOURCE_FULL_RANGE):
    raise ValueError('unexpected planar input')
if min(w, h) < 2 or w % 2 or h % 2:
    raise ValueError('invalid plane geometry')
fmt = vs.YUV420P10
blank = core.std.BlankClip(width=w, height=h, format=fmt, length=1,
                           fpsnum=FPS_NUM, fpsden=FPS_DEN)
template = blank.get_frame(0)
sizes = [(w * 2, h), (w, h // 2),
         (w, h // 2)]
allocated = sum(template.get_stride(p) * rows for p, (_, rows) in enumerate(sizes))
frames = []
while marker := data.readline(512):
    if marker != b'FRAME\\n' or (len(frames) + 1) * allocated > RAW_INPUT_LIMIT:
        raise ValueError('invalid or oversized raw clip')
    frame = template.copy()
    for p, (width, rows) in enumerate(sizes):
        ptr = frame.get_write_ptr(p).value
        stride = frame.get_stride(p)
        if stride < width or stride != template.get_stride(p):
            raise ValueError('unexpected plane stride')
        spans = [(ptr, width * rows)] if stride == width else (
            (ptr + y * stride, width) for y in range(rows))
        for addr, size in spans:
            buf = (ctypes.c_ubyte * size).from_address(addr)
            if data.readinto(buf) != size:
                raise EOFError('incomplete frame')
    frames.append(frame)
if not frames:
    raise ValueError('empty input')
print('MOTION_RAW_INPUT_READY', time.monotonic(), allocated * len(frames),
      file=sys.stderr, flush=True)
source = core.std.BlankClip(clip=blank, length=len(frames))
def select_owned(n, f):
    return frames[n]
source = core.std.ModifyFrame(source, clips=source, selector=select_owned)
"""
CFR_TEN_BIT_SCRIPT = VIRTUAL_SCRIPT.replace(
    'source=core.ffms2.Source(source=SOURCE, cache=False)', CFR_OWNED_INPUT_SCRIPT)

RAW_VIRTUAL_SCRIPT = VIRTUAL_SCRIPT.replace('source=core.ffms2.Source(source=SOURCE, cache=False)',RAW_INPUT_SCRIPT)


def stamp(sec):
    sec = max(0, int(sec))
    return f'{sec//3600:02d}:{sec//60%60:02d}:{sec%60:02d}'

def found(n):
    for c in (shutil.which(n), '/opt/homebrew/bin/'+n, '/usr/local/bin/'+n):
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return None

def analyze(ffprobe, source):
    r = subprocess.run([ffprobe,'-v','error','-show_entries',
        'format=duration:stream=index,codec_type,codec_name,profile,width,height,avg_frame_rate,r_frame_rate,time_base,pix_fmt,color_transfer,color_primaries,color_space,color_range,chroma_location,sample_aspect_ratio,duration:stream_tags=alpha_mode,ALPHA_MODE:stream_side_data=rotation,side_data_type:stream_disposition=attached_pic',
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


PLUS_SCRIPT = (RAW_VIRTUAL_SCRIPT[:RAW_VIRTUAL_SCRIPT.index('sup=core.mv.Super')] +
               PLUS_MOTION + RAW_VIRTUAL_SCRIPT[RAW_VIRTUAL_SCRIPT.index('first=round'):])

# A terminal segment can have fewer than six trailing frames. Read its
# bounded input to EOF and check actual neighbour coverage before publishing.
PLUS_TAIL_SCRIPT = PLUS_SCRIPT.replace(
    'sup=core.mv.Super',
    'if (round((PRE_ROLL+DURATION)*60)-1)*24 > (len(frames)-1)*60: raise RuntimeError("Missing final neighbour")\nsup=core.mv.Super')
PLUS_SCRIPT = PLUS_SCRIPT.replace(RAW_INPUT_SCRIPT,STREAM_INPUT)

class PerformanceLimit(RuntimeError):
    def __init__(self):
        super().__init__('unsupported_performance')


class SegmentRequestCancelled(Exception):
    pass


class SegmentEngine:
    def __init__(self,source,root,ffmpeg,ffprobe,vspipe,env,fps,origin,duration,audio,width=960,cache_mib=256,budget=420,seek_strategy="fast"):
        self.raw_height=None
        self.resources=None
        self.raw_slot=threading.Lock()
        self.request_context=threading.local()
        self.pts_video=False
        self.verify_cfr=False
        self.allow_pts_repair=True
        self.motion_color_args=()
        self.motion_color_filter=''
        self.source_full_range=False
        self.motion_pixel_format='yuv420p'
        self.require_realtime=False
        self.require_owned_input=False
        self.fixed_plan=False
        self.slow_motion_run=0
        self.last_motion_index=None
        self.pts_counts=collections.Counter()
        # Optional diagnostic overlay. Disabled for all historical experiments.
        self.fast_marker=False
        self.source=source;self.root=root;self.ffmpeg=ffmpeg;self.ffprobe=ffprobe;self.vspipe=vspipe
        self.env=env; self.fps=fps;self.origin=origin;self.duration=duration;self.audio=audio;self.width=width
        self.video_filter=f'scale={width}:-2:flags=fast_bilinear,format=yuv420p'
        self.pts_video_filter=f'scale={width}:-2:flags=fast_bilinear:out_range=tv,format=yuv420p'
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

    def preserve_dimensions(self, width, height, *, full_range=False, ten_bit=False):
        if self.width != width or width%2 or height%2:
            raise RuntimeError('bridge_unsupported_resolution')
        self.source_full_range=full_range
        self.motion_pixel_format='yuv420p10le' if ten_bit else 'yuv420p'
        self.video_filter=f'format={self.motion_pixel_format}'
        if full_range:
            self.video_filter=('scale=iw:ih:flags=fast_bilinear:in_range=pc:out_range=pc,'
                               f'{self.video_filter},setparams=range=full')
        self.pts_video_filter=self.video_filter

    def check_motion_throughput(self,index,length,elapsed):
        if not self.require_realtime or length<1.5:
            return
        if self.last_motion_index != index-1 or elapsed<length:
            self.slow_motion_run=0
        self.last_motion_index=index
        if elapsed>=length:
            self.slow_motion_run+=1
        if self.slow_motion_run>=3:
            raise PerformanceLimit()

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

    def video_claim(self, route, payload=0):
        if self.resources is None:
            return contextlib.nullcontext()
        if route == 'cfr_raw' and getattr(self, 'use_plus', False):
            return self.resources.claim(route, payload, plus=True)
        return self.resources.claim(route, payload)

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
                requests = (['-r','20'] if getattr(self,'use_plus',False) and self.width==2560 else [])
                vsp=launch([self.vspipe,*requests,'-c','y4m',str(script),'-'],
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
                match=re.search(r'MOTION_RAW_INPUT_READY ([0-9.]+) ([0-9]+)',(work/'vspipe.log').read_text(errors='replace'))
                if not match and getattr(self,'use_plus',False):
                    raise RuntimeError('incomplete input validation')
                if match:
                    if self.resources is not None:
                        self.resources.record_payload(int(match[2]))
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
        filter_args=['-vf',self.motion_color_filter] if self.motion_color_filter else []
        key_interval = '120'
        codec = ['libx264','-preset','ultrafast','-tune','zerolatency','-crf','25']
        if getattr(self,'use_plus',False) and self.width == 2560:
            codec = ['h264_videotoolbox','-allow_sw','0','-realtime','1','-b:v','54000000','-bf','0',
                     '-profile:v','constrained_baseline','-coder','cavlc','-max_ref_frames','1','-max_slice_bytes','32768']
            key_interval = '15'
        return [self.ffmpeg,'-hide_banner','-nostdin','-y','-v','error',
                '-f','yuv4mpegpipe','-i','pipe:0','-map','0:v:0',
                '-an',*filter_args,'-c:v',*codec,'-pix_fmt',self.motion_pixel_format,*self.motion_color_args,'-fps_mode','cfr','-r','60',
                '-g',key_interval,'-keyint_min',key_interval,'-sc_threshold','0',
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
                   f'{self.pts_video_filter},'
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
            f'SOURCE_FULL_RANGE={self.source_full_range!r}\n'
            f'DECODE_LOG={str(work/"decode.log")!r}\nFIRST={round(absolute*60)}\n'
            f'COUNT={round(length*60)}\nFINAL={start+length>=self.duration-0.001!r}\n'
            + RAW_INPUT_SCRIPT + '\n' + RENDER_SCRIPT, encoding='utf-8')
        try:
            with self.video_claim('pts', RAW_LIMIT):
                self.run_motion_pipeline(work, script, self.motion_mux(output,start,length), decoder)
        except ResourceBusy:
            raise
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
        mode=self.preferred_mode(i)
        with self.guard:
            if source=='http': self.requests[i]+=1
            self.request_events.append({'at_s':round(time.monotonic()-self.started,2),
                 'phase':self.phase,'index':i,'mode':mode,'source':source})
        output=self.root/('seg_%05d.ts'%i)
        with self.locks[i]:
            with self.guard:
                old_mode=self.segment_modes.get(i)
                if output.is_file() and (old_mode=='mvtools' or mode=='fast_seek_duplicate'):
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
                context24 = getattr(self,"context24",1.0) if self.fps==24 and (SEGMENT_SECONDS==2 or (SEGMENT_SECONDS==3 and getattr(self,"use_plus",False) and self.width==2560)) and self.verify_cfr else 1.0
                preroll=min(context24,abs_start)
                work=Path(tempfile.mkdtemp(prefix='seg%03d-'%i,dir=self.root))
                errlog=work/'ffmpeg.log'
                t0=time.monotonic()
                try:
                    tmp=work/'out.ts'
                    if mode=='fast_seek_duplicate':
                        # Only for deliberately selected seek diagnostic or labeled synthetic smoke test. Produces
                        # source-duplicate 60fps; NEVER claim this is interpolation.
                        vf=self.video_filter+',fps=60'
                        if self.motion_color_filter:
                            vf+=','+self.motion_color_filter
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
                             '-crf','25','-pix_fmt',self.motion_pixel_format,*self.motion_color_args,
                             '-g','120','-keyint_min','120','-sc_threshold','0',
                             '-frames:v',str(round(length*60)),
                             '-output_ts_offset',f'{start_rel:.3f}',
                             '-muxdelay','0','-muxpreload','0','-f','mpegts',str(tmp)]
                        with self.video_claim('duplicate'):
                            self.run(cmd,errlog,timeout=90)
                    elif self.pts_video:
                        self.render_pts_segment(work,tmp,start_rel,length)
                    else:
                        decode_start=abs_start-preroll
                        decode_length=length+preroll+context24
                        clip=work/'source.ffv1.mkv'
                        filters=self.video_filter
                        if self.verify_cfr:
                            filters='showinfo=checksum=0,'+filters
                        trace=['-v','info','-debug_ts'] if self.verify_cfr else ['-v','error']
                        # Keep the decoder from competing with motion analysis for every core.
                        decode_threads = ['-threads','4'] if getattr(self,'use_plus',False) and self.width==2560 else []
                        pre=[self.ffmpeg,'-hide_banner','-nostdin','-nostats','-y',*trace,*decode_threads,
                             '-ss',f'{decode_start:.5f}','-i',str(self.source),
                             '-t',f'{decode_length:.5f}','-map','0:v:0','-an',
                             '-vf',filters,
                             '-r',str(self.fps),'-fps_mode','cfr']
                        script=work/'motion.vpy'
                        prefix=(f'FPS_NUM={self.fps.numerator}\nFPS_DEN={self.fps.denominator}\n'
                                f'PRE_ROLL={preroll!r}\nDURATION={length!r}\n')
                        ff=self.motion_mux(tmp,start_rel,length)
                        raw_height=self.raw_height
                        expected = (cfr_payload_bound(self.width, raw_height-2, self.fps,
                                                      f'{decode_length:.5f}') if raw_height else 0)
                        ten_bit = self.motion_pixel_format == 'yuv420p10le'
                        if raw_height and ten_bit:
                            # Stride rounded separately for each 16-bit plane.
                            row_y = ((self.width * 2 + 63) // 64) * 64
                            row_uv = ((self.width + 63) // 64) * 64
                            rows = raw_height - 2
                            expected = (row_y + row_uv) * rows * (math.ceil(self.fps * Fraction(f'{decode_length:.5f}')) + 2)
                        max_raw = self.resources.raw_limit if self.resources is not None else RAW_INPUT_LIMIT
                        if self.resources is not None:
                            self.resources.record_cfr_quote(expected)
                        raw_ready=False
                        if raw_height and expected<=max_raw and self.raw_slot.acquire(blocking=False):
                            try:
                                with self.video_claim('raw_10bit' if ten_bit else 'cfr_raw',expected):
                                    raw_limit = expected if self.resources is not None and self.resources.enforced else RAW_INPUT_LIMIT
                                    shape = f'EXPECTED_SHAPE={(self.width, raw_height - 2)!r}\n' if ten_bit else ''
                                    body = CFR_TEN_BIT_SCRIPT if ten_bit else RAW_VIRTUAL_SCRIPT
                                    if getattr(self,'use_plus',False):
                                        near_end = start_rel+length+context24 > self.duration
                                        body = PLUS_TAIL_SCRIPT if near_end else PLUS_SCRIPT
                                    script.write_text(prefix+f'RAW_INPUT_LIMIT={raw_limit}\n'+shape+
                                                      f'SOURCE_FULL_RANGE={self.source_full_range!r}\n'+body,
                                                      encoding='utf-8')
                                    strict = ['-strict','-1'] if ten_bit else []
                                    self.run_motion_pipeline(work,script,ff,[*pre,*strict,'-f','yuv4mpegpipe','-'])
                                    raw_ready=tmp.is_file() and tmp.stat().st_size>=512
                            except ResourceBusy:
                                pass
                            except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
                                if self.stop.is_set():
                                    raise
                                if 'oversized raw clip' not in str(error):
                                    self.raw_height=None
                                self.record_work_stage('raw_fallback',0)
                            finally:
                                self.raw_slot.release()
                        if not raw_ready:
                            if self.require_owned_input:
                                if not raw_height or expected > max_raw or self.raw_height is None:
                                    raise RuntimeError('window_resource_limit')
                                raise ResourceBusy()
                            tmp.unlink(missing_ok=True)
                            prep_started=time.monotonic()
                            route='cfr_10bit' if self.motion_pixel_format=='yuv420p10le' else 'cfr_ffv1'
                            with self.video_claim(route):
                                try:
                                    self.run([*pre,'-c:v','ffv1',str(clip)],errlog,timeout=80)
                                    self.record_work_stage('decode_intermediate',time.monotonic()-prep_started)
                                    if self.resources is not None:
                                        self.resources.record_intermediate(clip.stat().st_size)
                                    script.write_text(f'SOURCE={str(clip)!r}\n'+prefix+VIRTUAL_SCRIPT,encoding='utf-8')
                                    self.run_motion_pipeline(work,script,ff)
                                finally:
                                    clip.unlink(missing_ok=True)
                        if self.verify_cfr:
                            clock=decoded_clock(work/'decode.log' if raw_ready else errlog,require_packets=True)
                            if not constant_spacing(*clock,self.fps):
                                tmp.unlink(missing_ok=True)
                                if not self.allow_pts_repair:
                                    raise TimelineError('timeline_analysis_required')
                                self.render_pts_segment(work,tmp,start_rel,length)
                    if not tmp.is_file() or tmp.stat().st_size<512:
                        raise RuntimeError('인코딩 구간 파일이 비어 있습니다')
                    self.check_segment_request()
                    with self.guard:
                        sec=time.monotonic()-t0
                        if mode=='mvtools':
                            self.check_motion_throughput(i,length,sec)
                        old_size=output.stat().st_size if output.is_file() else 0
                        tmp.replace(output)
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
                        'MVTools' if mode=='mvtools' else 'FAST-SEEK(복제)',
                        stamp(start_rel),stamp(start_rel+length),i,sec,length/max(0.001,sec),new_size/1e6),flush=True)
                    return output
                except (SegmentRequestCancelled, ResourceBusy):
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
                with contextlib.suppress(Exception):p.wait()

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


def make_master(has_audio, dimensions=(1920,1080)):
    stream=f'#EXT-X-STREAM-INF:BANDWIDTH=15000000,RESOLUTION={dimensions[0]}x{dimensions[1]},'
    if has_audio:
        return ('#EXTM3U\n#EXT-X-VERSION:3\n'
            '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="continuous",NAME="Continuous AAC",'
            'DEFAULT=YES,AUTOSELECT=YES,LANGUAGE="und",URI="audio.m3u8"\n'
            +stream+
            'FRAME-RATE=60.000,CODECS="avc1.42e028,mp4a.40.2",AUDIO="continuous"\n'
            'video.m3u8\n').encode()
    return ('#EXTM3U\n#EXT-X-VERSION:3\n'
        +stream+
        'FRAME-RATE=60.000,CODECS="avc1.42e028"\nvideo.m3u8\n').encode()


