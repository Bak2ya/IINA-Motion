#!/usr/bin/env python3
"""Playback position telemetry and stream requests."""
from __future__ import annotations
import bisect
from collections import deque
import math
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from experiment2d_r3 import Handler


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
