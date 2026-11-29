"""Bounded, on-demand AAC production for full-length bridge sessions."""
from collections import OrderedDict, deque
from dataclasses import dataclass, field
import math
from pathlib import Path
import subprocess
import tempfile
import threading
import time

from experiment2d_r3 import get_stream_start

SEGMENT_SECONDS = 4
WINDOW_SECONDS = 32
WINDOW_SEGMENTS = WINDOW_SECONDS // SEGMENT_SECONDS
# 8 seconds is an integer number of 1024-sample AAC frames at 48 kHz.
PREROLL_SECONDS = 8
CACHE_WINDOWS = 4
WINDOW_BYTE_LIMIT = 2 * 1024 * 1024
ENCODE_TIMEOUT = 45


@dataclass
class AudioWindow:
    index: int
    first: int = 0
    stop: int = WINDOW_SEGMENTS
    parts: list = field(default_factory=list)
    cancel: threading.Event = field(default_factory=threading.Event)
    waiters: int = 0
    done: bool = False
    error: Exception | None = None


class LongAudio:
    def __init__(self, source, root, ffmpeg, ffprobe, duration, audio_map='0:a:0'):
        self.source = source
        self.root = root
        self.ffmpeg = ffmpeg
        self.ffprobe = ffprobe
        self.duration = duration
        self.audio_map = audio_map
        self.count = math.ceil(duration / SEGMENT_SECONDS)
        self.changed = threading.Condition()
        self.closed = threading.Event()
        self.active = None
        self.worker = None
        self.windows = OrderedDict()
        self.requests = 0
        self.encodes = 0
        self.cancelled_tails = 0
        self.seek_window = None
        self.cache_hits = 0
        self.encode_timings = deque(maxlen=512)
        self.engine = None

    def attach(self, engine):
        self.engine = engine

    def playlist(self):
        lines = ['#EXTM3U', '#EXT-X-VERSION:3', '#EXT-X-TARGETDURATION:4',
                 '#EXT-X-MEDIA-SEQUENCE:0', '#EXT-X-PLAYLIST-TYPE:VOD']
        for index in range(self.count):
            seconds = min(SEGMENT_SECONDS, self.duration - index * SEGMENT_SECONDS)
            lines.extend((f'#EXTINF:{seconds:.3f},', f'audio_{index:05d}.ts'))
        return ('\n'.join([*lines, '#EXT-X-ENDLIST']) + '\n').encode()

    def mark_seek(self, seconds):
        with self.changed:
            self.seek_window = (int(seconds // WINDOW_SECONDS), time.monotonic() + 2.0)

    def read(self, index, urgent=False):
        if not 0 <= index < self.count:
            raise IndexError(index)
        window, offset = divmod(index, WINDOW_SEGMENTS)
        queued_at = time.monotonic()
        with self.changed:
            self.requests += 1
            while not self.closed.is_set():
                parts = self.windows.get(window)
                if parts is not None and parts[offset] is not None:
                    self.cache_hits += 1
                    self.windows.move_to_end(window)
                    return parts[offset]
                if self.active is None:
                    count = min(WINDOW_SEGMENTS,self.count-window*WINDOW_SEGMENTS)
                    # Eight-second boundaries stay on the original 48 kHz AAC packet grid.
                    # A cold jump can begin here without reading the earlier part of the window.
                    first = offset - offset % (PREROLL_SECONDS // SEGMENT_SECONDS)
                    stop = next((i for i in range(offset+1,count) if parts and parts[i] is not None),count)
                    self.active = AudioWindow(window, first, stop)
                    self.worker = threading.Thread(target=self.produce, args=(self.active, queued_at),
                                                   name='motion-aac', daemon=True)
                    self.worker.start()
                job = self.active
                if job.index == window and job.first <= offset < job.stop and not job.cancel.is_set():
                    relative = offset - job.first
                    job.waiters += 1
                    try:
                        self.changed.wait_for(lambda: (len(job.parts)>relative or job.done or self.closed.is_set()))
                        if len(job.parts)>relative:
                            return job.parts[relative]
                        if job.error:
                            raise job.error
                        if not job.cancel.is_set():
                            break
                    finally:
                        job.waiters -= 1
                    continue
                marked = self.seek_window
                priority = urgent or (marked and marked[0]==window and queued_at<=marked[1])
                if priority and not job.waiters and not job.cancel.is_set():
                    job.cancel.set()
                self.changed.wait()
        raise RuntimeError('AAC window cancelled')

    def produce(self, job, queued_at):
        started_at = time.monotonic()
        try:
            first_part_s, ffmpeg_s = self.encode(job)
            with self.changed:
                self.encodes += 1
                if self.engine:
                    self.encode_timings.append({
                        'window': job.index, 'started_s': round(started_at - self.engine.started, 4),
                        'queue_s': round(started_at - queued_at, 4), 'first_part_s': first_part_s,
                        'ffmpeg_s': ffmpeg_s, 'encode_and_validate_s': round(time.monotonic() - started_at, 4),
                    })
        except Exception as error:
            with self.changed:
                if job.cancel.is_set():
                    self.cancelled_tails += 1
                else:
                    job.error = error
        finally:
            with self.changed:
                if job.parts and job.error is None:
                    count = min(WINDOW_SEGMENTS,self.count-job.index*WINDOW_SEGMENTS)
                    parts = list(self.windows.get(job.index,(None,)*count))
                    for i,part in enumerate(job.parts,job.first):
                        if parts[i] is None:
                            parts[i] = part
                    self.windows[job.index] = tuple(parts)
                    self.windows.move_to_end(job.index)
                    if len(self.windows) > CACHE_WINDOWS:
                        self.windows.popitem(last=False)
                job.done = True
                self.active = None
                self.changed.notify_all()

    def encode(self, job):
        base = job.index * WINDOW_SECONDS
        begin = base + job.first * SEGMENT_SECONDS
        end = min(self.duration, base + job.stop * SEGMENT_SECONDS)
        preroll = PREROLL_SECONDS if begin else 0
        decode_start = begin - preroll
        length = end - decode_start
        # Account for encoder priming. The discarded preroll is aligned to the
        # global AAC packet grid, so following windows start on the same clock.
        timestamp_offset = decode_start + (1024 / 48000 if preroll else 0)
        with tempfile.TemporaryDirectory(prefix='motion-aac-', dir=self.root) as folder:
            work = Path(folder)
            command = [
                self.ffmpeg, '-hide_banner', '-nostdin', '-y', '-v', 'error',
                '-ss', f'{decode_start:.6f}', '-i', str(self.source),
                '-map', self.audio_map, '-vn',
                '-af', f'aresample=async=1:first_pts=0,apad,atrim=duration={length:.6f},asetpts=PTS-STARTPTS',
                '-ar', '48000', '-ac', '2', '-c:a', 'aac', '-b:a', '160k',
                '-muxdelay', '0', '-muxpreload', '0', '-output_ts_offset', f'{timestamp_offset:.6f}',
                '-f', 'hls', '-hls_time', str(SEGMENT_SECONDS), '-hls_list_size', '0',
                '-hls_playlist_type', 'vod', '-hls_segment_type', 'mpegts', '-hls_flags', 'temp_file',
                '-hls_segment_filename', str(work / 'part_%05d.ts'), str(work / 'audio.m3u8'),
            ]
            engine = self.engine
            first = preroll // SEGMENT_SECONDS
            count = math.ceil((end - begin) / SEGMENT_SECONDS)
            part_bytes = 0
            first_part_s = None
            ffmpeg_started = time.monotonic()
            if self.closed.is_set() or job.cancel.is_set() or (engine and engine.stop.is_set()):
                raise RuntimeError('AAC window cancelled')
            with subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as process:
                if engine:
                    engine.register(process)
                try:
                    while True:
                        if self.closed.is_set() or job.cancel.is_set() or (engine and engine.stop.is_set()):
                            raise RuntimeError('AAC window cancelled')
                        if time.monotonic() - ffmpeg_started >= ENCODE_TIMEOUT:
                            raise subprocess.TimeoutExpired(command[0], ENCODE_TIMEOUT)
                        status = process.poll()
                        if status:
                            raise RuntimeError('AAC window encoding failed')
                        while len(job.parts) < count:
                            index = len(job.parts)
                            part = work / f'part_{first + index:05d}.ts'
                            # ffmpeg renames only a completed, closed fragment.
                            if not part.is_file():
                                break
                            if index == 0:
                                anchor = get_stream_start(self.ffprobe, part, 'a:0', timeout=4)
                                if anchor is None or abs(anchor - begin) > 0.025:
                                    raise RuntimeError('AAC window timestamp mismatch')
                                first_part_s = round(time.monotonic() - ffmpeg_started, 4)
                            part_bytes += part.stat().st_size
                            if part_bytes > WINDOW_BYTE_LIMIT:
                                raise RuntimeError('AAC window size exceeded')
                            data = part.read_bytes()
                            if not data or data[0] != 0x47:
                                raise RuntimeError('AAC window invalid MPEG-TS')
                            with self.changed:
                                job.parts.append(data)
                                self.changed.notify_all()
                        if status == 0:
                            if len(job.parts) != count:
                                raise RuntimeError('AAC window fragment missing')
                            return first_part_s, round(time.monotonic() - ffmpeg_started, 4)
                        self.closed.wait(0.02)
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.wait()
                    if engine:
                        engine.unregister(process)

    def close(self):
        with self.changed:
            self.closed.set()
            worker = self.worker
            self.changed.notify_all()
        if worker:
            worker.join(timeout=6)

    def snapshot(self):
        with self.changed:
            return {'strategy': 'on-demand AAC within 32s windows; aligned 8s preroll; 4s HLS fragments',
                    'audio_requests': self.requests, 'encoder_passes': self.encodes,'cancelled_tails':self.cancelled_tails,
                    'window_cache_hits': self.cache_hits, 'encode_timings': list(self.encode_timings),
                    'window_cache_count': len(self.windows),
                    'window_cache_bytes': sum(len(b) for window in self.windows.values() for b in window if b is not None)}
