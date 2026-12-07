#!/usr/bin/env python3
"""Seek-aware scheduling and playback telemetry."""
from __future__ import annotations
from collections import Counter, deque
import threading
import time

from experiment2e_playhead import Telemetry
from experiment2d_r3 import SegmentEngine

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
