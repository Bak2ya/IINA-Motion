"""Select genuine source-rate or interpolated video on one HLS time axis."""
from collections import Counter, OrderedDict
from contextlib import nullcontext, suppress
from pathlib import Path
import subprocess
import tempfile
import threading
import time
from frame_timeline import TimelineError, decoded_clock


class AdaptiveVideo:
    # Keep fallback video separate from the existing MVTools cache.
    CACHE_BYTES = 24 * 1024 * 1024
    ERRORS = (OSError, RuntimeError, subprocess.SubprocessError)

    @staticmethod
    def supported(meta, fps, width):
        return (meta.get('codec_name') == 'h264' and meta.get('pix_fmt') == 'yuv420p'
                and 23 <= fps <= 31 and meta['height'] * width <= 1080 * meta['width'])

    def __init__(self, engine, position):
        self.engine = engine
        self.seconds = engine.video_seg_seconds
        self.position = position
        self.position_at = None
        self.paused = False
        self.changed = threading.Condition()
        self.native_encoder = threading.Lock()
        self.locks = [threading.Lock() for _ in range(engine.count)]
        self.choices = {}
        self.cached = OrderedDict()
        self.cache_size = 0
        self.counts = Counter()
        self.failed = set()
        self.audio_failed = set()
        self.closed = False
        self.worker = None
        self.job = None
        self.pending = None
        self.revision = 0
        self.retry_after = 0.0

    def update_playhead(self, position, seek=False, paused=False):
        with self.changed:
            if seek and self.index(position) != self.index(self.position):
                self.revision += 1
                self.pending = None
                self.changed.notify_all()
            self.position = position
            self.position_at = time.monotonic()
            self.paused = paused

    def index(self, position):
        return min(self.engine.count - 1, int(position // self.seconds))

    def mode_at(self, position):
        index = self.index(position)
        with self.changed:
            if index in self.failed or int(position // 4) in self.audio_failed:
                return 'unavailable'
            return self.choices.get(index, 'pending')

    def record_audio(self, index, ok):
        with self.changed:
            if ok:
                self.audio_failed.discard(index)
            else:
                self.audio_failed.add(index)
                self.counts['delivery_errors'] += 1

    def snapshot(self):
        with self.changed:
            return dict(self.counts, native_cache_bytes=self.cache_size)

    def motion_bytes(self, index):
        with self.engine.guard:
            # Reading under the existing LRU lock prevents eviction during the read.
            if self.engine.segment_modes.get(index) == 'mvtools':
                with suppress(FileNotFoundError):
                    return (self.engine.root / f'seg_{index:05d}.ts').read_bytes()
        return None

    def schedule(self, index):
        # Caller holds changed. At most one job is running and one is queued.
        if (self.closed or time.monotonic() < self.retry_after or index >= self.engine.count
                or index in self.choices or index == self.job):
            return
        if self.pending is not None:
            return
        self.pending = index
        if self.worker is None:
            self.worker = threading.Thread(target=self.prepare, name='motion-adaptive', daemon=True)
            self.worker.start()
        self.changed.notify_all()

    def prepare(self):
        while True:
            with self.changed:
                if self.closed or self.engine.stop.is_set() or self.pending is None:
                    self.worker = None
                    return
                index, self.pending = self.pending, None
                if index in self.choices:
                    continue
                self.job = index
            try:
                self.engine.process_segment(index, 'adaptive_prepare')
            except self.ERRORS:
                with self.changed:
                    self.counts['motion_errors'] += 1
                    self.retry_after = time.monotonic() + 4
                    self.pending = None
            finally:
                with self.changed:
                    self.job = None
                    self.changed.notify_all()

    def native_bytes(self, index):
        with self.changed:
            data = self.cached.get(index)
            if data is not None:
                self.cached.move_to_end(index)
                return data

        start = index * self.seconds
        end = min(self.engine.duration, start + self.seconds)
        engine = self.engine
        with self.native_encoder, engine.sem, tempfile.TemporaryDirectory(prefix='native-', dir=engine.root) as tmp:
            if engine.stop.is_set():
                raise RuntimeError('video stopped')
            part = Path(tmp) / 'source.ts'
            # Keep source PTS on a fine clock. Quantizing to 29.97 fps can
            # round the last source packet past the following 60 fps IDR.
            filters = (f'trim=start={start:.6f}:end={end:.6f},'
                       +engine.video_filter)
            audit = getattr(engine, 'verify_cfr', False)
            trace = ['-v', 'info', '-debug_ts'] if audit else ['-v', 'error']
            if audit:
                filters += ',showinfo=checksum=0'
            if engine.motion_color_filter:
                filters+=','+engine.motion_color_filter
            command = [
                engine.ffmpeg, '-hide_banner', '-nostdin', '-nostats', *trace, '-y',
                '-ss', str(start), '-copyts', '-start_at_zero', '-i', str(engine.source),
                '-map', '0:v:0', '-an', '-vf', filters,
                '-fps_mode', 'passthrough', '-enc_time_base', '1:90000',
                '-c:v', 'libx264', '-level:v', '4.2', '-preset', 'ultrafast',
                '-tune', 'zerolatency', '-crf', '25', *engine.motion_color_args,
                '-g', '120', '-keyint_min', '120', '-sc_threshold', '0',
                '-mpegts_flags', '+initial_discontinuity', '-muxdelay', '0', '-muxpreload', '0',
                '-f', 'mpegts', str(part),
            ]
            log = Path(tmp) / 'ffmpeg.log'
            with (engine.video_claim('hls_source') if getattr(engine, 'resources', None) else nullcontext()):
                engine.run(command, log, timeout=8)
            if audit:
                try:
                    decoded_clock(log, require_packets=True, min_frames=1)
                except TimelineError as error:
                    with engine.guard:
                        engine.failures[index] = str(error)
                    raise
            if not 512 <= part.stat().st_size <= self.CACHE_BYTES:
                raise RuntimeError('invalid source-rate fragment')
            data = part.read_bytes()
            if data[0] != 0x47:
                raise RuntimeError('invalid source-rate MPEG-TS')

        with self.changed:
            self.cached[index] = data
            self.cache_size += len(data)
            while self.cache_size > self.CACHE_BYTES:
                _, evicted = self.cached.popitem(last=False)
                self.cache_size -= len(evicted)
        return data

    def read(self, index, initial_position=None):
        if not 0 <= index < self.engine.count:
            raise IndexError(index)
        with self.locks[index]:
            with self.changed:
                if initial_position is not None:
                    self.update_playhead(initial_position, seek=True)
                revision = self.revision
                mode = self.choices.get(index)
                elapsed = 0 if self.paused or self.position_at is None else time.monotonic() - self.position_at
                lead = index * self.seconds - self.position - elapsed
            try:
                if mode == 'native':
                    data = self.native_bytes(index)
                else:
                    data = self.motion_bytes(index)
                    if mode == 'motion' and data is None:
                        for _ in range(2):
                            self.engine.process_segment(index, 'http')
                            data = self.motion_bytes(index)
                            if data is not None:
                                break
                        if data is None:
                            raise RuntimeError('interpolated fragment unavailable')

                    # Only spend buffer that is safely ahead of the playhead.
                    wait = min(1.05, max(0.0, lead - 0.35)) if initial_position is None else 0
                    if mode is None and data is None and 0 < wait and lead <= 6:
                        deadline = time.monotonic() + wait
                        with self.changed:
                            self.schedule(index)
                            while self.revision == revision and not self.closed:
                                remaining = deadline - time.monotonic()
                                if remaining <= 0 or index not in (self.pending, self.job):
                                    break
                                self.changed.wait(remaining)
                        data = self.motion_bytes(index)

                    mode = 'motion' if data is not None else 'native'
                    if data is None:
                        data = self.native_bytes(index)
            except self.ERRORS:
                with self.changed:
                    self.failed.add(index)
                    self.counts['delivery_errors'] += 1
                raise

            with self.changed:
                self.failed.discard(index)
                if index not in self.choices:
                    # Stable URL bytes across retries and demuxer probes. A later
                    # interpolation result can only be used on a future fragment.
                    self.choices[index] = mode
                    self.counts[mode + '_segments'] += 1
                if self.revision == revision and lead <= 6:
                    self.schedule(index + 1)
            return data, mode

    def close(self):
        with self.changed:
            self.closed = True
            self.pending = None
            worker = self.worker
            self.changed.notify_all()
        if worker:
            worker.join(timeout=8)
