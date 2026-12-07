#!/usr/bin/env python3
"""Single-pass AAC encoding for short streams."""
from __future__ import annotations

import math
from pathlib import Path
import threading

from experiment2d_r3 import SEGMENT_SECONDS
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
