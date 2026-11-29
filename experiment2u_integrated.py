#!/usr/bin/env python3
"""IINA-Motion 2U: two-second video segments with work-conserving, seek-priority encoder slots; 4s continuous AAC.

The default shared policy restores the proven 2M two-slot baseline. Optional
adjacent prewarm starts only after the seek target has been prepared. All paths use only
real MVTools, do not block normal HTTP and do not modify IINA global settings.

Video segment duration is local to this experiment's Python process; it is
NEVER written into the user's mpv/IINA preferences. --video-segment-seconds=4
provides an A/B fallback to the already-tested 2L video layout.

Real playback: all generated video segments are genuine MVTools, no duplicate
frames and no HTTP 503 request-gating. An UPDATED IINA probe sets file-local
mpv cache options before loading the test stream. Stop the experiment safely
if playhead telemetry is absent or speculative GET requests run far beyond playhead.
The 2I.4 permission-enabled single-file probe passed. HLS effectiveness is still unverified.
"""
from __future__ import annotations
import argparse
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
import contextlib
import hmac
import http.server
import json
import math
import os
from pathlib import Path
import platform
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from bridge_long_audio import LongAudio
from bridge_adaptive_video import AdaptiveVideo
from bridge_video_windows import serve_windows
from bridge_indexed_video import serve_indexed
from source_cadence import verified_cadence
from frame_timeline import PTS_COUNTS, TIMELINE_REASONS, TimelineError
from motion_diagnostics import MEDIA_REASONS, media_fields, numeric_fields, VIDEO_FIELDS
from experiment2e_playhead import Handler2E
from experiment2h_request_gate import AdaptiveEngine, AdaptiveTelemetry, AdaptiveTelemetryWithPrewarm
from experiment2d_r33 import SinglePassAudio
from experiment2d_r3 import analyze, check_stream, choose, ffms_env, found, get_stream_start, make_master

import experiment2d_r3 as _video_engine_module
from bisect import bisect_right

CACHE_OPTIONS = {'cache':'yes','cache-secs':'12','demuxer-max-bytes':'32MiB',
                 'demuxer-readahead-secs':'2','demuxer-hysteresis-secs':'3'}

class CacheTelemetry(AdaptiveTelemetryWithPrewarm):
    def __init__(self, engine):
        super().__init__(engine)
        self.client_profile = 'missing'
        self.client_profile_counts = Counter()
        self.client_profile_note = ''
        self.client_last_report_at = None
        self.stage_reports=[]

    def push(self, position, paused, jump, kind):
        if not getattr(self.engine,'interactive_seek',False):
            return super().push(position,paused,jump,kind)
        sample=AdaptiveTelemetry.push(self,position,paused,jump,kind)
        adaptive=getattr(self.engine,'adaptive_video',None)
        if adaptive:
            adaptive.update_playhead(position,seek=sample['jump'],paused=paused)
        elif sample['jump']:
            if kind=='seek_cached':
                self.engine.cancel_pending_prewarm()
            else:
                self.engine.prewarm_seek(position)
        return sample

    def record_config(self, profile, note):
        profile = profile if profile in ('hook_ok','hook_verified','hook_write_only','hook_partial','hook_fail','hook_missing') else 'unknown'
        with self.lock:
            self.client_profile_counts[profile] += 1
            self.client_profile = profile
            self.client_profile_note = note[:480]
            self.client_last_report_at = round(time.monotonic() - self.engine.started, 3)

    def record_stage(self, body):
        stage=str(body.get('stage',''))[:24]
        if stage not in ('on_load','on_preloaded','file_loaded','postload'):
            return False
        names=set(CACHE_OPTIONS)
        values={}
        for k,v in (body.get('options',{}) or {}).items():
            if k not in names or not isinstance(v,dict): continue
            values[k]={'write_accepted':bool(v.get('write_accepted')),
                'verified':bool(v.get('verified')),
                'readback':str(v.get('readback',''))[:40],
                'error':str(v.get('error',''))[:180]}
        event={'at_s':round(time.monotonic()-self.engine.started,3),
            'stage':stage,'writes':sum(v['write_accepted'] for v in values.values()),
            'verified':sum(v['verified'] for v in values.values()),'options':values}
        with self.lock:
            if len(self.stage_reports)<15:self.stage_reports.append(event)
        print('[2U 파일별 설정] %s: 쓰기=%d/5, 읽기 검증=%d/5'%(stage,event['writes'],event['verified']),flush=True)
        return True

    def config_snapshot(self):
        with self.lock:
            return {'reported_profile':self.client_profile,
                    'profile_reports':dict(self.client_profile_counts),
                    'profile_note':self.client_profile_note,
                    'last_profile_at_s':self.client_last_report_at,
                    'stage_reports':list(self.stage_reports),
                    'note':'Plugin file-local API call/readback status is NOT proof of effective HLS prefetch control. Observe HTTP request distance and user playback.'}

class BufferTelemetry(CacheTelemetry):
    """Read-only player side diagnostics; missing properties are NOT zeros."""
    NUMERIC = {'cache_pct': (0,100), 'cache_s': (0,86400), 'container_fps': (0,480), 'estimated_vf_fps': (0,480),
               'display_fps': (0,480), 'estimated_display_fps': (0,480),
               'vsync_ratio': (0,60), 'mistimed_frames': (0,100000000), 'vo_delayed_frames': (0,100000000),
               'drops': (0,100000000), 'decoder_drops': (0,100000000),
               'avsync_s': (-30,30)}
    BOOLS = {'cache_wait','vo_configured','seeking','demux_idle','display_sync_active'}

    def __init__(self, engine):
        super().__init__(engine)
        self.diag_samples=deque(maxlen=3000)
        self.last_received_monotonic=None
        self.wait_start=None
        self.wait_intervals=[]
        self.last_cache_wait=None
        self.metric_rejections=0

    def push_diagnostic(self, position, paused, jump, kind, metrics):
        sample=self.push(position,paused,jump,kind)
        clean={}
        for key, value in metrics.items():
            if key in self.BOOLS and type(value) is bool:clean[key]=value
            elif key in self.NUMERIC and type(value) in (int,float):
                low,high=self.NUMERIC[key]
                if math.isfinite(value) and low<=value<=high:
                    clean[key]=round(float(value),3)
                else:self.metric_rejections+=1
        record={'at_s':sample['at_s'],'position_s':sample['position_s'],
                'paused':paused,'jump':sample['jump'],**clean}
        with self.lock:
            self.last_received_monotonic=time.monotonic()
            self.diag_samples.append(record)
            wait=clean.get('cache_wait')
            if wait is True and not paused:
                if self.wait_start is None:self.wait_start=sample['at_s']
                if self.last_cache_wait is not True:
                    print('[2U BUFFER] mpv paused-for-cache=true @ '+str(round(position,2))+'s',flush=True)
            elif wait is False or paused:
                if self.wait_start is not None:
                    self.wait_intervals.append({'start_s':self.wait_start,'end_s':sample['at_s'],
                        'duration_s':round(sample['at_s']-self.wait_start,3)})
                    print('[2U BUFFER] mpv cache-wait 종료 / %.2fs'%(sample['at_s']-self.wait_start),flush=True)
                    self.wait_start=None
            if wait is not None:
                self.last_cache_wait=wait
        return record

    def diagnostics_snapshot(self):
        with self.lock:
            samples=list(self.diag_samples)
            intervals=list(self.wait_intervals)
            current_wait=self.wait_start
            errors=self.metric_rejections
            jumps=list(self.jumps)
        if current_wait is not None and samples:
            intervals.append({'start_s':current_wait,'end_s':samples[-1]['at_s'],
                'duration_s':round(samples[-1]['at_s']-current_wait,3),'still_waiting_at_last_sample':True})
        coverage={name:sum(name in s for s in samples) for name in self.BOOLS|set(self.NUMERIC)}
        maxima={}
        for name in ('cache_s','cache_pct','drops','decoder_drops','avsync_s',
                     'container_fps','estimated_vf_fps','display_fps','estimated_display_fps',
                     'vsync_ratio','mistimed_frames','vo_delayed_frames'):
            values=[s[name] for s in samples if name in s]
            if values:
                maxima[name]={'min':min(values),'max':max(values),'last':values[-1]}
        plateau=[]
        start=None
        for last,cur in zip(samples,samples[1:]):
            should_hold=(not last['paused'] and not cur['paused'] and
                         not last['jump'] and not cur['jump'] and
                         0<cur['at_s']-last['at_s']<=3 and
                         abs(cur['position_s']-last['position_s'])<0.06)
            if should_hold:
                if start is None:start=last['at_s']
            elif start is not None:
                if last['at_s']-start>=1.5:
                    plateau.append({'start_s':start,'end_s':last['at_s'],
                                    'duration_s':round(last['at_s']-start,3)})
                start=None
        if start is not None and samples[-1]['at_s']-start>=1.5:
            plateau.append({'start_s':start,'end_s':samples[-1]['at_s'],
                            'duration_s':round(samples[-1]['at_s']-start,3)})
        seek_progress=[]
        for j in jumps:
            near=[s for s in samples if s['at_s']>=j['at_s'] and s['at_s']<=j['at_s']+15 and
                  abs(s['position_s']-j['to_s'])>=.5 and not s['paused']]
            seek_progress.append({'at_s':j['at_s'],'target_s':j['to_s'],
                'time_until_playhead_progress_s':round(near[0]['at_s']-j['at_s'],3) if near else None})
        return {'samples_recorded':len(samples),'coverage':coverage,
                'mpv_property_values':maxima,'cache_wait_intervals':intervals,
                'cache_wait_count':len(intervals),
                'cache_wait_observed_seconds':round(sum(i['duration_s'] for i in intervals),3),
                'suspected_playhead_plateaus':plateau,
                'seek_playhead_progress':seek_progress,
                'metric_rejections':errors,
                'samples_tail':samples[-90:],
                'limitations':['cache properties reflect mpv internal state, not actual visible first-frame timing',
                    'playhead plateau can also be pause/seek/decoder behavior, not definitive buffering',
                    'missing property fields are unavailable, not zero',
                    'real rendered video frame and audible A/V sync still require user observation']}

    def snapshot(self, request_events):
        """2U video segment size is 2 or 4; never publish legacy 4s-only distance math."""
        out=super().snapshot(request_events)
        with self.lock:
            positions=list(self.samples)
        times=[s['at_s'] for s in positions]
        near=ahead=behind=matched=unknown=0
        examples=[]
        for req in request_events:
            if req.get('source')!='http':continue
            t=float(req.get('at_s') or 0)
            k=bisect_right(times,t)-1
            if k<0 or t-times[k]>4:
                unknown+=1;continue
            sample=positions[k]
            distance=self.engine.video_seg_seconds*int(req['index'])-sample['position_s']
            matched+=1
            if distance>24:ahead+=1
            elif distance<-16:behind+=1
            else:near+=1
            if len(examples)<35:
                examples.append({'request_at_s':t,'segment':req['index'],
                    'reported_playhead_s':sample['position_s'],
                    'ahead_s':round(distance,1),'telemetry_age_s':round(t-sample['at_s'],2)})
        out['http_request_comparison']={
            'video_segment_seconds':self.engine.video_seg_seconds,
            'matched_with_recent_playhead':matched,'unmatched_or_stale':unknown,
            'near_roughly_16s_back_24s_forward':near,
            'far_ahead_over_24s_suspected_prefetch':ahead,
            'far_behind_over_16s':behind,'examples':examples,
            'important':'2U segment-duration-aware comparison. Seek-before-position-report is NOT automatically runaway prefetch.'}
        return out

    def seek_request_classification(self, engine):
        with self.lock:jumps=list(self.jumps)
        with engine.prefetch_lock:obs=list(engine.prefetch_observations)
        candidates=[o for o in obs if o['far_ahead']]
        anticipated=[]
        for o in candidates:
            for j in jumps:
                if 0<=j['at_s']-o['at_s']<=2.5 and abs(engine.video_seg_seconds*o['segment']-j['to_s'])<=max(8,2*engine.video_seg_seconds):
                    anticipated.append({'request_at_s':o['at_s'],'segment':o['segment'],
                            'next_seek_at_s':j['at_s'],'seek_target_s':j['to_s'],
                            'distance_before_seek_s':o['ahead_s']})
                    break
        return {'raw_far_ahead_count':len(candidates),
                'likely_seek_anticipation_count':len(anticipated),
                'likely_seek_anticipation':anticipated,
                'other_far_ahead_count':len(candidates)-len(anticipated),
                'note':'Retrospective classification only; requests preceding a seek are not necessarily speculative background prefetch.'}

class NoDuplicateEngine(AdaptiveEngine):
    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        self.video_seg_seconds=int(_video_engine_module.SEGMENT_SECONDS)
        self.runaway_event=threading.Event()
        self.runaway_reason=None
        self.far_ahead_requests=deque(maxlen=200)
        self.far_ahead_unique=set()
        self.prefetch_observations=deque(maxlen=400)
        self.prefetch_lock=threading.Lock()
        self.runaway_threshold=4
        self.runaway_window_s=10.0
        self.runaway_distance_s=40.0
        self.observation_closed=False
        self.observation_closed_at_s=None
        self.ignored_after_user_completion=0

    def preferred_mode(self, index):
        return 'mvtools'

    def finish_observation(self):
        """Atomically close safety observation at user Return / final snapshot.
        Existing HTTP traffic during shutdown must not retrospectively
        convert a completed run to an unsafe run. Genuine pre-Return runaway
        is still checked by observe_http while the lock is held.
        """
        with self.prefetch_lock:
            if self.runaway_event.is_set():
                return False
            if not self.observation_closed:
                self.observation_closed=True
                self.observation_closed_at_s=round(time.monotonic()-self.started,4)
            return True

    def observe_http(self,index):
        sample=self.telemetry.latest() if self.telemetry else None
        when=time.monotonic()-self.started
        distance=(self.video_seg_seconds*index-float(sample['position_s'])) if sample else None
        far=(distance is not None and distance>self.runaway_distance_s)
        with self.prefetch_lock:
            if self.observation_closed:
                self.ignored_after_user_completion+=1
                return True
            self.prefetch_observations.append({'at_s':round(when,3),'segment':index,
                'playhead_s':sample['position_s'] if sample else None,
                'ahead_s':round(distance,2) if distance is not None else None,
                'far_ahead':far})
            if far:
                self.far_ahead_requests.append((when,index))
                self.far_ahead_unique.add(index)
                recent={i for t,i in self.far_ahead_requests if when-t<=self.runaway_window_s}
                if len(recent)>=self.runaway_threshold and not self.runaway_event.is_set():
                    self.runaway_reason=(f'{len(recent)} distinct segments >{self.runaway_distance_s:.0f}s ahead '
                        f'within {self.runaway_window_s:.0f}s. the intended mpv file-local prefetch limit may be ineffective or ignored.')
                    self.runaway_event.set()
                    self.stop.set()
                    print('[2U 안전 중단] '+self.runaway_reason,flush=True)
        return not self.runaway_event.is_set()

    def snapshot(self):
        result=super().snapshot()
        result['adaptive']['rule']='2U: 2R smoothness-validated shared baseline unchanged; natural playback and seek windows audited separately; no fake frames/503.'
        result['adaptive']['risk']='If mpv ignores cache options, IINA may prefetch too far. Early-abort stops runaway rather than sending bogus video.'
        with self.prefetch_lock:
            result['cache_probe_2s']={
                'intended_file_local_options':CACHE_OPTIONS,
                'requested_far_ahead_unique':len(self.far_ahead_unique),
                'far_ahead_indices':sorted(self.far_ahead_unique),
                'http_observations_tail':list(self.prefetch_observations)[-80:],
                'early_abort':self.runaway_event.is_set(),
                'abort_reason':self.runaway_reason,
                'observation_closed_at_s':self.observation_closed_at_s,
                'post_completion_requests_not_counted':self.ignored_after_user_completion,
                'observation_cutoff_note':'At user Return, safety guard closes atomically. GETs during server shutdown are not evidence of an in-test runaway.',
                'video_segment_seconds':self.video_seg_seconds,
                'threshold_unique_segments':self.runaway_threshold,
                'threshold_distance_s':self.runaway_distance_s,
                'threshold_window_s':self.runaway_window_s,
            }
        return result


class InstrumentedSemaphore:
    """Collect queue-wait and encode-slot timing, retaining exact semaphore(2) semantics."""
    def __init__(self, engine, initial):
        self.engine=engine
        self.original=threading.Semaphore(initial)
    def __enter__(self):
        engine=self.engine
        begin=time.monotonic()
        self.original.acquire()
        held=time.monotonic()
        self.engine.record_encode_event('slot_acquired',wait_s=round(held-begin,4))
        engine._trace_local.held_at=held
        return self
    def __exit__(self,typ,value,tb):
        engine=self.engine
        held=getattr(engine._trace_local,'held_at',None)
        self.engine.record_encode_event('slot_released',held_s=round(time.monotonic()-held,4) if held else None)
        engine._trace_local.held_at=None
        self.original.release()
        return False

class SeekLaneSemaphore:
    """Two non-interchangeable slots: one for regular work, one reserved for seek.

    Remote HTTP requests can arrive *before* mpv telemetry reports the position
    jump. Those far-away requests are treated as urgent, avoiding per-segment-lock
    priority inversion where prewarm would otherwise queue behind a target HTTP GET.
    A normal HTTP request can never borrow the seek slot, keeping it open for a jump.
    All work remains real MVTools and every normal request is eventually served.
    """
    def __init__(self,engine):
        self.engine=engine
        self.normal=threading.Semaphore(1)
        self.urgent=threading.Semaphore(1)
        self.guard=threading.Lock()
        self.counts=Counter()
        self.waits={'normal':[],'urgent':[]}
    def _classify(self):
        e=self.engine
        source=getattr(e._trace_local,'source',None)
        index=getattr(e._trace_local,'segment',None)
        if source=='jump_prewarm':return 'urgent','telemetry_seek'
        if source=='http' and index is not None:
            sample=e.telemetry.latest() if e.telemetry else None
            if sample:
                age=(time.monotonic()-e.started)-float(sample['at_s'])
                distance=e.video_seg_seconds*int(index)-float(sample['position_s'])
                # Only unusual far-away requests may bypass the normal lane;
                # the 40s runaway guard is retained independently.
                if 0<=age<2.5 and abs(distance)>40:
                    return 'urgent','http_before_seek_position_report'
        return 'normal','ordinary'
    def __enter__(self):
        e=self.engine
        lane,reason=self._classify()
        start=time.monotonic()
        (self.urgent if lane=='urgent' else self.normal).acquire()
        acquired=time.monotonic()
        wait=round(acquired-start,4)
        e._trace_local.held_at=acquired
        e._trace_local.held_lane=lane
        with self.guard:
            self.counts[lane]+=1
            self.counts[reason]+=1
            self.waits[lane].append(wait)
        e.record_encode_event('slot_acquired',wait_s=wait,lane=lane,lane_reason=reason)
        return self
    def __exit__(self,kind,value,tb):
        e=self.engine
        held=getattr(e._trace_local,'held_at',None)
        lane=getattr(e._trace_local,'held_lane',None)
        e.record_encode_event('slot_released',held_s=round(time.monotonic()-held,4) if held else None,
                              lane=lane)
        e._trace_local.held_at=None
        e._trace_local.held_lane=None
        (self.urgent if lane=='urgent' else self.normal).release()
        return False
    def summary(self):
        with self.guard:
            return {'policy':'reserved','normal_slots':1,'urgent_slots':1,
               'counts':dict(self.counts),
               'wait_seconds':{k:{'count':len(v),'max':max(v,default=0),'mean':round(sum(v)/len(v),4) if v else 0}
                               for k,v in self.waits.items()},
               'note':'Reserved seek lane is a hypothesis. No running encoder is canceled. Natural playback may slow.'}

class DynamicPrioritySemaphore:
    """Work-conserving 2-slot scheduler: queued seek work goes first on slot release.

    It never preempts an in-progress MVTools encode, never emits substitute frames,
    and never changes IINA/mpv global settings. Normal work can use both slots
    whenever no seek job is waiting. Priority applies only at actual slot admission.
    """
    def __init__(self,engine,capacity=2):
        self.engine=engine
        self.capacity=capacity
        self.cond=threading.Condition()
        self.active=0
        self.peak_active=0
        self.waiters={'normal':0,'urgent':0}
        self.counts=Counter()
        self.waits={'normal':[],'urgent':[]}
        self.urgent_priority_grants=0
        self.normal_admissions_with_two_slots=0
    def _classify(self):
        e=self.engine
        source=getattr(e._trace_local,'source',None)
        index=getattr(e._trace_local,'segment',None)
        if source=='jump_prewarm':return 'urgent','telemetry_seek'
        if source=='http' and index is not None:
            telemetry=e.telemetry
            sample=telemetry.latest() if telemetry else None
            if sample:
                age=(time.monotonic()-e.started)-float(sample['at_s'])
                distance=e.video_seg_seconds*int(index)-float(sample['position_s'])
                if 0<=age<2.5 and abs(distance)>40:
                    return 'urgent','http_before_seek_position_report'
                if 0<=age<2.5:
                    # First one or two segments at an already-reported seek target.
                    with telemetry.lock:
                        recent=telemetry.jumps[-1] if telemetry.jumps else None
                    if recent:
                        seek_age=(time.monotonic()-e.started)-float(recent['at_s'])
                        first=max(0,min(e.count-1,int(float(recent['to_s'])//e.video_seg_seconds)))
                        if 0<=seek_age<=4 and int(index) in (first,min(e.count-1,first+1)):
                            return 'urgent','near_recent_seek_target'
        return 'normal','ordinary'
    def __enter__(self):
        e=self.engine
        lane,reason=self._classify()
        began=time.monotonic()
        with self.cond:
            self.waiters[lane]+=1
            try:
                while self.active>=self.capacity or (lane=='normal' and self.waiters['urgent']>0):
                    self.cond.wait()
                # Lock held: no normal job can steal this newly opened slot from a waiting seek job.
                if lane=='urgent' and self.waiters['normal']>0:
                    self.urgent_priority_grants+=1
                if lane=='normal' and self.active==1:
                    self.normal_admissions_with_two_slots+=1
                self.active+=1
                self.peak_active=max(self.peak_active,self.active)
                self.counts[lane]+=1
                self.counts[reason]+=1
                self.waits[lane].append(round(time.monotonic()-began,4))
            finally:
                self.waiters[lane]-=1
        acquired=time.monotonic()
        e._trace_local.held_at=acquired
        e._trace_local.held_lane=lane
        e.record_encode_event('slot_acquired',wait_s=round(acquired-began,4),
                              lane=lane,lane_reason=reason)
        return self
    def __exit__(self,kind,value,tb):
        e=self.engine
        held=getattr(e._trace_local,'held_at',None)
        lane=getattr(e._trace_local,'held_lane',None)
        e.record_encode_event('slot_released',held_s=round(time.monotonic()-held,4) if held else None,
                              lane=lane)
        e._trace_local.held_at=None
        e._trace_local.held_lane=None
        with self.cond:
            self.active-=1
            if self.active<0:raise AssertionError('negative active encoder count')
            self.cond.notify_all()
        return False
    def summary(self):
        with self.cond:
            return {'policy':'dynamic','capacity':self.capacity,
              'peak_concurrent_jobs':self.peak_active,
              'counts':dict(self.counts),
              'priority_grants_when_normal_waiting':self.urgent_priority_grants,
              'normal_second_slot_admissions':self.normal_admissions_with_two_slots,
              'waiters_at_end':dict(self.waiters),'active_at_end':self.active,
              'wait_seconds':{k:{'count':len(v),'max':max(v,default=0),
                        'mean':round(sum(v)/len(v),4) if v else 0} for k,v in self.waits.items()},
              'note':'Non-preemptive seek-first admission only; existing MVTools jobs always finish. No reserved idle slot.'}

class SeekTimelineEngine(NoDuplicateEngine):
    """Read-only server-side spans. No encoder, cache policy or 503 changes."""
    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        self._trace_local=threading.local()
        self._trace_guard=threading.Lock()
        self.encode_events=deque(maxlen=1200)
        self.work_stage_events=deque(maxlen=2048)
        self.audio_http_events=deque(maxlen=768)
        self.interactive_seek=False
        self.seek_queue=threading.Condition(self.prewarm_lock)
        self.next_seek=None
        self.seek_revision=0
        self.seek_worker=None
        self.seek_dispatch=Counter()
        self.sem=InstrumentedSemaphore(self,2)
        self.lane_policy='shared'
        self.warm_next=True
        self.adjacent_attempts=0
        self.adjacent_successes=0
        self.adjacent_skipped_cached=0
        self.adjacent_skipped_boundary=0
        self.adjacent_skipped_inflight=0
        self.adjacent_failures=[]
        self.adjacent_launch_delay_s=0.06
        self.adjacent_policy='parallel' 
    def configure_seek_adjacent(self,enabled):
        self.warm_next=bool(enabled)

    def configure_lane_policy(self,policy):
        if policy not in ('dynamic','reserved','shared'):
            raise ValueError('unsupported lane policy')
        self.lane_policy=policy
        if policy=='dynamic':self.sem=DynamicPrioritySemaphore(self,2)
        elif policy=='reserved':self.sem=SeekLaneSemaphore(self)
        else:self.sem=InstrumentedSemaphore(self,2)
    def playlist(self):
        # Original engine hardcodes targetduration=4. 2U must advertise actual 2s video.
        original=super().playlist()
        return original.replace(b'#EXT-X-TARGETDURATION:4',
                                ('#EXT-X-TARGETDURATION:'+str(self.video_seg_seconds)).encode())

    def prewarm_seek(self, position):
        """Start target first; try adjacent segment in parallel with remaining
        shared slot. No encoder preemption and no fake/partial video segments.
        Adjacent work is best-effort only. Two regular 2M shared slots remain.
        """
        index=max(0,min(self.count-1,int(position//self.video_seg_seconds)))
        if self.interactive_seek:
            with self.seek_queue:
                # Retain only the latest target. A running encoder is allowed
                # to finish, so both existing shared slots remain usable.
                if self.next_seek is not None:
                    self.seek_dispatch['superseded']+=1
                self.seek_revision+=1
                self.next_seek=(index,time.monotonic()+.18,self.seek_revision)
                if self.seek_worker is None:
                    self.seek_worker=threading.Thread(target=self.run_latest_seek,daemon=True,name='motion-seek')
                    self.seek_worker.start()
                self.seek_queue.notify()
            return
        with self.prewarm_lock:
            if index in self.prewarm_inflight or self.jump_prewarm_attempts>=self.max_prewarm:return
            self.prewarm_inflight.add(index)
            self.jump_prewarm_attempts+=1
        target_started=threading.Event()
        def target_worker():
            try:
                target_started.set()
                self.process_segment(index,source='jump_prewarm')
                with self.prewarm_lock:self.jump_prewarm_successes+=1
                print('[2U SEEK PREWARM] target #'+str(index)+' ready',flush=True)
            except Exception as e:
                with self.prewarm_lock:self.jump_prewarm_failures.append(str(e)[:200])
                print('[2U SEEK PREWARM] target #'+str(index)+' failed: '+str(e),flush=True)
            finally:
                target_started.set()
                with self.prewarm_lock:self.prewarm_inflight.discard(index)
        threading.Thread(target=target_worker,daemon=True,name=f'2s-target-{index}').start()
        if not self.warm_next:return
        following=index+1
        if following>=self.count:
            with self.prewarm_lock:self.adjacent_skipped_boundary+=1
            return
        def adjacent_worker():
            # Yield to the target-start path; no guaranteed CPU/GPU priority.
            target_started.wait(timeout=.35)
            time.sleep(self.adjacent_launch_delay_s)
            if self.stop.is_set() or self.observation_closed:return
            with self.guard:
                cached=(self.segment_modes.get(following)=='mvtools' and
                        (self.root/('seg_%05d.ts'%following)).is_file())
            if cached:
                with self.prewarm_lock:self.adjacent_skipped_cached+=1
                return
            with self.prewarm_lock:
                if following in self.prewarm_inflight:
                    self.adjacent_skipped_inflight+=1
                    return
                self.prewarm_inflight.add(following)
                self.adjacent_attempts+=1
            try:
                self.process_segment(following,source='jump_adjacent_parallel')
                with self.prewarm_lock:self.adjacent_successes+=1
                print('[2U SEEK PARALLEL] next #'+str(following)+' ready',flush=True)
            except Exception as e:
                with self.prewarm_lock:self.adjacent_failures.append(type(e).__name__+': '+str(e)[:180])
                print('[2U SEEK PARALLEL] next #'+str(following)+' failed: '+str(e),flush=True)
            finally:
                with self.prewarm_lock:self.prewarm_inflight.discard(following)
        threading.Thread(target=adjacent_worker,daemon=True,name=f'2s-adjacent-{following}').start()

    def cancel_pending_prewarm(self):
        with self.seek_queue:
            self.seek_revision+=1
            if self.next_seek is not None:
                self.seek_dispatch['superseded']+=1
            self.next_seek=None
            self.seek_queue.notify()

    def run_latest_seek(self):
        while True:
            with self.seek_queue:
                if self.next_seek is None or self.stop.is_set():
                    self.seek_worker=None
                    return
                index, when, revision = self.next_seek
                wait = when-time.monotonic()
                if wait>0:
                    self.seek_queue.wait(timeout=wait)
                    continue
                self.next_seek=None
            with self.guard:
                cached=self.segment_modes.get(index)=='mvtools' and (self.root/('seg_%05d.ts'%index)).is_file()
            if cached:
                with self.prewarm_lock:
                    self.seek_dispatch['already_ready']+=1
                continue
            with self.prewarm_lock:
                self.jump_prewarm_attempts+=1
            try:
                self._trace_local.seek_revision=revision
                self.process_segment(index,source='jump_prewarm')
                with self.prewarm_lock:
                    self.jump_prewarm_successes+=1
            except _video_engine_module.ObsoletePrewarm:
                with self.prewarm_lock:
                    self.seek_dispatch['superseded_before_encode']+=1
            except Exception:
                with self.prewarm_lock:
                    self.seek_dispatch['failed']+=1

    def check_encode_admission(self, index, source):
        if self.interactive_seek and source=='jump_prewarm':
            with self.seek_queue:
                if getattr(self._trace_local,'seek_revision',None)!=self.seek_revision:
                    raise _video_engine_module.ObsoletePrewarm()

    def snapshot(self):
        out=super().snapshot()
        out['video_segment_seconds']=self.video_seg_seconds
        out['encoder_lane_policy']=self.lane_policy
        with self.prewarm_lock:
            out['seek_dispatch']=dict(self.seek_dispatch)
            out['seek_adjacent_probe']={
                'enabled':self.warm_next,
                'target_prewarms':self.jump_prewarm_attempts,
                'adjacent_attempts':self.adjacent_attempts,
                'adjacent_successes':self.adjacent_successes,
                'skipped_already_cached':self.adjacent_skipped_cached,
                'skipped_at_stream_end':self.adjacent_skipped_boundary,
                'skipped_already_inflight':self.adjacent_skipped_inflight,
                'failures':list(self.adjacent_failures),
                'policy':'target first, then launch next in parallel after 60ms; 2M shared two-slot baseline (non-preemptive)',
                'limits':'best-effort; may add encoding work and alter buffer or seek times'
            }
        out['encoder_lane_metrics']=(self.sem.summary() if isinstance(self.sem,(SeekLaneSemaphore,DynamicPrioritySemaphore)) else
           {'policy':'shared','normal_slots':2,'urgent_slots':0,'note':'2M baseline semaphore(2)'})
        if self.times:
            out['min_speed_x']=round(min(self.video_seg_seconds / max(.001,x) for x in self.times),2)
            out['slow_segments']=sum(x>self.video_seg_seconds for x in self.times)
        return out

    def record_encode_event(self,event,**fields):
        row={'at_s':round(time.monotonic()-self.started,4),
             'segment':getattr(self._trace_local,'segment',None),
             'source':getattr(self._trace_local,'source',None),
             'event':event,**fields}
        with self._trace_guard:self.encode_events.append(row)

    def record_work_stage(self, stage, duration):
        row = {'at_s':round(time.monotonic()-self.started,4),
               'segment':getattr(self._trace_local,'segment',None),
               'source':getattr(self._trace_local,'source',None),
               'stage':stage,'duration_s':round(duration,4)}
        with self._trace_guard:self.work_stage_events.append(row)

    def record_audio_http(self, index, requested_at):
        row = {'segment':index, 'requested_s':round(requested_at-self.started,4),
               'ready_s':round(time.monotonic()-self.started,4)}
        with self._trace_guard:self.audio_http_events.append(row)

    def work_timing_snapshot(self):
        with self._trace_guard:
            return {'video':list(self.work_stage_events),'audio_http':list(self.audio_http_events)}
    def process_segment(self,index,source='http'):
        self._trace_local.segment=index
        self._trace_local.source=source
        began=time.monotonic()
        self.record_encode_event('requested')
        try:
            output=super().process_segment(index,source=source)
            self.record_encode_event('ready',duration_s=round(time.monotonic()-began,4))
            return output
        except Exception as ex:
            self.record_encode_event('error',duration_s=round(time.monotonic()-began,4),
                                     error=type(ex).__name__)
            raise
        finally:
            self._trace_local.segment=None
            self._trace_local.source=None
    def encode_timeline_snapshot(self):
        with self._trace_guard:return list(self.encode_events)


def seek_timeline_report(telemetry,engine):
    """Correlate local monotonic clock of reported seek, video work and responses.
    A server-side ready/response is not a decoded or displayed frame.
    """
    with telemetry.lock:
        jumps=list(telemetry.jumps)
        diag=list(telemetry.diag_samples)
    events=engine.encode_timeline_snapshot()
    with engine.guard:
        responses=list(engine.http_responses)
    timelines=[]
    def delta(event_t,at_s):
        return round(event_t-at_s,4) if event_t is not None else None
    def first(items, key):
        return min((e[key] for e in items if e.get(key) is not None),default=None)
    for j in jumps:
        t=float(j['at_s']); target=float(j['to_s']); seg=max(0,min(engine.count-1,int(target//engine.video_seg_seconds)))
        # Segment can be requested shortly before telemetry; include next chunk for HLS seek preroll.
        near={seg, min(engine.count-1,seg+1)}
        starts=[x for x in events if x['segment'] in near and t-2.5<=x['at_s']<=t+15]
        requested=[x for x in starts if x['event']=='requested']
        slots=[x for x in starts if x['event']=='slot_acquired']
        ready=[x for x in starts if x['event']=='ready']
        served=[x for x in responses if x['index'] in near and t-2.5<=x['at_s']<=t+15]
        progress=[s for s in diag if t<=s['at_s']<=t+15 and not s['paused']
                  and abs(s['position_s']-target)>=.5]
        seeking_true=[s for s in diag if t<=s['at_s']<=t+12 and s.get('seeking') is True]
        seeking_false=[s for s in diag if t<=s['at_s']<=t+12 and s.get('seeking') is False]
        first_cache=[s for s in diag if t<=s['at_s']<=t+12 and s.get('cache_s',0)>0.25]
        # Draw conservative conclusions: no actual output frame monitor.
        timelines.append({'reported_at_s':t,'target_s':target,'target_segment':seg,
            'video_segment_seconds':engine.video_seg_seconds,
            'near_segment_indices':sorted(near),
            'first_worker_request_from_seek_s':delta(first(requested,'at_s'),t),
            'first_encode_slot_acquired_from_seek_s':delta(first(slots,'at_s'),t),
            'first_segment_ready_from_seek_s':delta(first(ready,'at_s'),t),
            'first_http_response_prepared_from_seek_s':delta(first(served,'at_s'),t),
            'first_player_cache_available_from_seek_s':delta(first(first_cache,'at_s'),t),
            'first_playhead_progress_from_seek_s':delta(first(progress,'at_s'),t),
            'seeking_true_samples':len(seeking_true),
            'seeking_false_samples':len(seeking_false),
            'near_segment_events':starts[-35:]})
    return {'seek_count':len(timelines),'seek_events':timelines,
        'video_segment_seconds':engine.video_seg_seconds,
        'encode_events_tail':events[-140:],
        'diagnostics_period_requested_ms':220,
        'notes_video_segment_experiment':'2s video / 4s AAC previously tested in real IINA; actual visible seek latency not measured',
        'notes':['Server video ready/HTTP response prepared time is not on-screen frame time',
                 'Timing relative to first PLUGIN-REPORTED seek; HTTP requests may arrive slightly before',
                 'mpv seeking and demuxer states are read-only and may be absent',
                 'No render timestamp or user-visible buffering duration can be established precisely']}

class LocalStreamServer(http.server.ThreadingHTTPServer):
    daemon_threads=True
    request_queue_size=16


def entry_playlist(playlist, offset):
    """Open an EVENT at the real target. Its full timeline survives the VOD reload."""
    return playlist.replace(b'#EXT-X-PLAYLIST-TYPE:VOD',
                            f'#EXT-X-PLAYLIST-TYPE:EVENT\n#EXT-X-START:TIME-OFFSET={offset:.3f},PRECISE=NO'.encode()
                            ).replace(b'#EXT-X-ENDLIST\n', b'')


class CacheHandler(Handler2E):
    def authorize(self):
        if not getattr(self.server,'authenticated_stream',False):
            return True
        supplied=re.fullmatch(r'/s/([0-9a-f]{32})(/.*)',self.path)
        if not supplied or not hmac.compare_digest(supplied[1],self.server.telemetry_token):
            self.send_error(403,'Invalid token')
            return False
        self.path=supplied[2]
        return True

    def do_HEAD(self):
        if self.authorize():
            if getattr(self.server,'authenticated_stream',False) and self.path in ('/entry.m3u8','/entry-video.m3u8','/entry-audio.m3u8'):
                self.send_response(200)
                self.send_header('Content-Type','application/vnd.apple.mpegurl')
                self.end_headers()
            else:
                super().do_HEAD()

    def do_GET(self):
        if not self.authorize():
            return
        parsed=urllib.parse.urlsplit(self.path)
        if self.server.authenticated_stream:
            if parsed.path=='/entry.m3u8':
                master=self.server.master.replace(b'audio.m3u8',b'entry-audio.m3u8').replace(b'video.m3u8',b'entry-video.m3u8')
                if getattr(self.server.engine,'adaptive_video',None):
                    master=master.replace(b',FRAME-RATE=60.000',b'')
                return self.respond(master,'application/vnd.apple.mpegurl')
            if parsed.path in ('/entry-video.m3u8','/entry-audio.m3u8'):
                playlist=self.server.engine.playlist() if parsed.path=='/entry-video.m3u8' else self.server.audio_playlist
                with self.server.prepare_lock:
                    offset=self.server.entry_offset
                if not self.server.telemetry.sample_count:
                    playlist=entry_playlist(playlist,offset)
                return self.respond(playlist,'application/vnd.apple.mpegurl')
        if parsed.path=='/motion-prepare' and self.server.authenticated_stream:
            if not self.server.prepare_lock.acquire(blocking=False):
                return self.send_error(409)
            try:
                qs=urllib.parse.parse_qs(parsed.query)
                position=float(qs.get('pos',[''])[0])
                if not math.isfinite(position) or not 0<=position<self.server.engine.duration:
                    return self.send_error(400)
                if self.server.prepare_count>=2 or self.server.telemetry.sample_count:
                    return self.send_error(409)
                self.server.prepare_count+=1
                prepared=self.server.prepare_at(position)
                self.server.entry_offset=prepared['from_s']
                return self.respond(json.dumps(prepared,allow_nan=False).encode(),'application/json')
            except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
                return self.send_error(500,'Target A/V unavailable')
            finally:
                self.server.prepare_lock.release()
        if parsed.path=='/motion-report' and self.server.authenticated_stream:
            engine=self.server.engine
            state=engine.snapshot()
            payload={'video':{**numeric_fields(state,VIDEO_FIELDS),'seek_dispatch':state.get('seek_dispatch',{})},
                     'pts_timeline':numeric_fields(state.get('pts_timeline'),PTS_COUNTS),
                     'audio':self.server.audio_manager.snapshot(),
                     'playback_diagnostics':self.server.telemetry.diagnostics_snapshot(),
                     'work_timing':engine.work_timing_snapshot()}
            if getattr(engine,'adaptive_video',None):
                payload['adaptive']=engine.adaptive_video.snapshot()
            return self.respond(json.dumps(payload,allow_nan=False).encode(),'application/json')
        if parsed.path=='/motion2ucfg':
            qs=urllib.parse.parse_qs(parsed.query)
            if qs.get('token',[''])[0]!=self.server.telemetry_token:
                return self.send_error(403,'Invalid token')
            raw=qs.get('payload',[''])[0]
            if len(raw)>3500: return self.send_error(413,'Too large')
            try:
                payload=json.loads(raw)
                if not isinstance(payload,dict) or not isinstance(payload.get('options'),dict):
                    raise ValueError('invalid stage payload')
                if not self.server.telemetry.record_stage(payload): raise ValueError('invalid stage')
                return self.respond(b'{"ok":true}', 'application/json')
            except (ValueError,TypeError,OverflowError):
                return self.send_error(400,'Invalid stage data')

        if parsed.path=='/motion2e':
            qs=urllib.parse.parse_qs(parsed.query,keep_blank_values=True)
            if qs.get('token',[''])[0]!=self.server.telemetry_token:
                with self.server.telemetry.lock:self.server.telemetry.rejected+=1
                return self.send_error(403,'Invalid token')
            try:
                position=float(qs.get('pos',[''])[0])
                if not math.isfinite(position) or not 0<=position<=self.server.engine.duration+.5:
                    raise ValueError('invalid position')
                raw=qs.get('diag',['{}'])[0]
                if len(raw)>500:return self.send_error(413,'Diagnostics too large')
                metrics=json.loads(raw)
                if not isinstance(metrics,dict):raise ValueError('invalid diagnostics')
                paused=qs.get('paused',['0'])[0]=='1'
                jump=qs.get('jump',['0'])[0]=='1'
                kind=qs.get('kind',['tick'])[0][:16]
                audio_manager=getattr(self.server,'audio_manager',None)
                if jump and kind=='seek_native' and isinstance(audio_manager,LongAudio):
                    audio_manager.mark_seek(position)
                self.server.telemetry.push_diagnostic(position,paused,jump,kind,metrics)
                self.server.telemetry.record_config(qs.get('cfg',['hook_missing'])[0],
                                                    qs.get('cfgnote',[''])[0])
                engine=self.server.engine
                with engine.guard:
                    failed=next(((index,reason) for index,reason in engine.failures.items()
                                 if reason in TIMELINE_REASONS),None)
                if failed:
                    index,issue=failed
                    return self.respond(json.dumps({'ok':True,'video_mode':'unavailable','video_index':index,
                                                    'timeline_error':issue}).encode(),'application/json')
                adaptive=getattr(engine,'adaptive_video',None)
                if adaptive:
                    state={'ok':True,'video_mode':adaptive.mode_at(position),'video_index':adaptive.index(position)}
                    return self.respond(json.dumps(state).encode(),'application/json')
                return self.respond(b'{"ok":true}', 'application/json')
            except (ValueError,TypeError,OverflowError,IndexError):
                return self.send_error(400,'Invalid diagnostics')
        audio=re.fullmatch(r'/audio_(\d{5})\.ts',parsed.path)
        if audio:
            adaptive=getattr(self.server.engine,'adaptive_video',None)
            manager=self.server.audio_manager
            continuous=isinstance(manager,LongAudio)
            if continuous or adaptive:
                index=int(audio[1])
                try:
                    requested_at=time.monotonic()
                    data=manager.read(index) if continuous else manager.get(index).read_bytes()
                    self.server.engine.record_audio_http(index,requested_at)
                    if adaptive:
                        adaptive.record_audio(index,ok=True)
                    return self.respond(data,'video/mp2t')
                except IndexError:
                    return self.send_error(404)
                except (OSError,RuntimeError,subprocess.TimeoutExpired):
                    if adaptive:
                        adaptive.record_audio(index,ok=False)
                    return self.send_error(500,'AAC fragment unavailable')
        m=re.fullmatch(r'/seg_(\d{5})\.ts',parsed.path)
        if m and int(m.group(1))<self.server.engine.count:
            if not self.server.engine.observe_http(int(m.group(1))):
                # An explicit safety shutdown, not a request-defer protocol.
                # Never return an invalid/duplicated 60fps segment.
                self.close_connection=True
                return
            adaptive=getattr(self.server.engine,'adaptive_video',None)
            if adaptive:
                try:
                    data,_=adaptive.read(int(m[1]))
                except AdaptiveVideo.ERRORS:
                    return self.send_error(500,'Video segment unavailable')
                return self.respond(data,'video/mp2t')
        return super().do_GET()

def wait_for_test(engine,telemetry):
    print('\n▶ 2U 실기: 영상 재생바가 01:20을 넘어갈 때까지 탐색하지 마세요 (최초 자연 재생 60초 이상 확인 목적).')
    print('▶ 01:20을 넘긴 후에 03:15 → 00:30 → 04:00 탐색. 첫 탐색 전 60초 미달이면 검증 미완료로 기록됩니다.')
    print('▶ 2R과 같은 MVTools/인코더/캐시 설정 유지. 자연 재생과 탐색 후를 구분해 측정합니다.')
    print('▶ 터미널 Return은 모든 시험 후 한 번만 누르세요. 자동 안전 중단이면 로그만 보내면 됩니다.')
    done=threading.Event()
    def reader():
        try: input('▶ 실험 완료 후 Return: ')
        except EOFError: pass
        done.set()
    threading.Thread(target=reader,daemon=True,name='2s-user-return').start()
    milestones=set()
    warned=False
    while not done.wait(0.3):
        if engine.runaway_event.is_set(): return False
        with telemetry.lock:
            first_seek=bool(telemetry.jumps)
            positions=list(telemetry.samples)
        if first_seek and not warned:
            warned=True
            if '60' not in milestones:
                print('[2U 안내] 첫 탐색을 60초 연속 재생 검증 전에 감지했어요. 재생 테스트는 계속되지만 60초 인증은 미달로 저장됩니다.',flush=True)
        if not first_seek and positions:
            pos=positions[-1]['position_s']
            for threshold in (30,60,80):
                key=str(threshold)
                if pos>=threshold and key not in milestones:
                    milestones.add(key)
                    print('[2U 자연 재생 진행] 동영상 위치 %02d:%02d 도달 / %s'%(threshold//60,threshold%60,
                          '60초 목표 달성 후보 (최종 분석에서 검증)' if threshold==60 else '01:20 이후 탐색 진행 가능' if threshold==80 else '아직 탐색하지 마세요'),flush=True)
    return engine.finish_observation()

def bridge_duration(duration, fps, meta, start_at, pts_video=False):
    if not math.isfinite(duration) or duration < 2 or duration > 12 * 3600:
        raise RuntimeError('bridge_unsupported_duration')
    if not pts_video and not 0 < fps < 45:
        raise RuntimeError('bridge_unsupported_fps')
    if (meta.get('video_tracks') != 1 or
            meta.get('sample_aspect_ratio') not in (None,'N/A','0:1','1:1') or
            any(side.get('rotation') for side in meta.get('side_data_list', []))):
        raise RuntimeError('bridge_unsupported_tracks')
    # FlowFPS needs a neighbouring source frame. Exclude only the source's
    # terminal GOP tail where it cannot produce a true interpolated pair.
    video_duration = float(meta['duration']) if meta.get('duration') not in (None,'N/A') else duration
    usable = min(duration, video_duration)
    if not pts_video:
        usable -= max(2/float(fps), 0.05)
    usable = math.floor(usable * 60) / 60
    if usable < 1 or not 0 <= start_at < usable:
        raise RuntimeError('bridge_unsupported_position')
    return usable


def bridge_video_width(meta):
    if meta.get('codec_name') not in ('h264','hevc'):
        raise RuntimeError('bridge_unsupported_codec')
    if meta.get('pix_fmt') not in ('yuv420p','yuvj420p') or meta.get('color_transfer') in ('smpte2084','arib-std-b67'):
        raise RuntimeError('bridge_unsupported_pixel_format')
    width,height=int(meta.get('width') or 0),int(meta.get('height') or 0)
    if not (640 <= width <= 3840 and 360 <= height <= 2160):
        raise RuntimeError('bridge_unsupported_resolution')
    return min(1920,width) // 2 * 2


def bridge_audio_map(meta, selected):
    indices=meta.get('audio_indices', [])
    if not indices:
        raise RuntimeError('bridge_missing_audio')
    if selected == -1 or (selected is None and len(indices) == 1):
        return '0:a:0'
    if selected not in indices:
        raise RuntimeError('bridge_audio_selection_unavailable')
    return f'0:{selected}'


def run(ns):
    worker_started=time.monotonic()
    # VIDEO ONLY: experiment-level module constant, confined to this one process.
    # The already imported SinglePassAudio binds 4s segment duration at import.
    _video_engine_module.SEGMENT_SECONDS=ns.video_segment_seconds
    if SinglePassAudio.__init__.__globals__['SEGMENT_SECONDS'] != 4:
        raise RuntimeError('AAC segment duration invariant broken; refusing to run')
    print(f'[2U VIDEO] video={ns.video_segment_seconds}s, audio=4s (separate HLS renditions)',flush=True)
    print('[2U ENCODER LANES] policy='+ns.seek_lane_policy+' (reserved=1 ordinary+1 seek; shared=2 unrestricted; dynamic=2 available, seek-first queue)',flush=True)
    ffmpeg,ffprobe,vspipe=(found(t) for t in ('ffmpeg','ffprobe','vspipe'))
    if not ffmpeg or not ffprobe or (not vspipe and not ns.mock_video):
        raise RuntimeError('ffmpeg / ffprobe / vspipe 설치가 필요합니다.')
    src=ns.input or (choose() if platform.system()=='Darwin' else None)
    if src is None:
        print('[2U] 파일 선택 취소');return 0
    if not src.is_file():raise RuntimeError('원본 파일을 열 수 없습니다.')
    def stage(name):
        if ns.bridge_ready_file:
            progress=ns.bridge_ready_file.with_name('progress.json')
            temp=progress.with_suffix('.worker')
            temp.write_text(json.dumps({'stage':name}))
            temp.replace(progress)

    stage('source')
    analysis_started=time.monotonic()
    duration,fps,meta,audio=analyze(ffprobe,src)
    metadata_fps=fps
    analysis_start_s=round(analysis_started-worker_started,4)
    bridge_mode = ns.bridge_ready_file is not None or ns.bridge_media_check
    native_track = ns.original_first
    audio_map='0:a:0'
    width=1920
    pts_video=False
    source_info=media_fields({'fps':float(fps),'width':meta.get('width'),'height':meta.get('height'),
                             'codec':meta.get('codec_name') or 'other'})
    if bridge_mode:
        try:
            width=bridge_video_width(meta)
            if not native_track:
                audio_map=bridge_audio_map(meta,ns.audio_stream_index)
            rate, cadence=verified_cadence(ffprobe,src,duration,meta,fps,ns.source_cadence_cache)
            source_info['cadence']=media_fields({'cadence':cadence})['cadence']
            if rate is not None:
                fps=rate
                source_info['fps']=round(float(rate),4)
                source_info['timeline']='cfr'
            elif cadence['status']=='variable':
                pts_video=True
                source_info['timeline']='pts'
            else:
                raise RuntimeError('bridge_timeline_analysis_required')
            ns.seconds=bridge_duration(duration,fps,meta,ns.start_at,pts_video)
            source_info['supported']=True
            source_info['adaptive_eligible']=bool(not pts_video and AdaptiveVideo.supported(meta,fps,width))
        except RuntimeError as error:
            reason=str(error).removeprefix('bridge_')
            source_info.update(supported=False,reason=reason if reason in MEDIA_REASONS else 'backend_error')
            raise
        finally:
            if ns.bridge_ready_file:
                info=ns.bridge_ready_file.with_name('source-info.json')
                info.write_text(json.dumps(source_info))
        # Enough for sustained playback, with an additional bounded revisit allowance.
        ns.budget = math.ceil(ns.seconds / 2) + 1200
    elif duration<ns.seconds:
        raise RuntimeError('5분 이상 길이의 영상이 필요합니다.')
    analysis_s=round(time.monotonic()-analysis_started,4)
    print('[2U SOURCE FPS] processing_rate=%s'%fps,flush=True)
    if not audio or not (pts_video or 0<fps<45):raise RuntimeError('45fps 미만 영상과 오디오가 필요합니다.')
    if not ns.mock_video and not bridge_mode:
        if meta.get('codec_name')!='h264' or '10' in str(meta.get('pix_fmt') or '') or meta.get('color_transfer') in ('smpte2084','arib-std-b67'):
            raise RuntimeError('이번 시험은 H.264 8-bit SDR 원본만 지원합니다.')
        if int(meta.get('width') or 0)<1920 or int(meta.get('height') or 0)<1080:
            raise RuntimeError('1080p 이상 원본만 지원합니다.')
    out=ns.output_dir or Path(__file__).resolve().parent/'2U_결과'
    out.mkdir(parents=True,exist_ok=True)
    start=time.monotonic()
    report={'experiment':'2U','goal':'Certify at least 60s genuinely uninterrupted natural playback using 2R/2S smooth MVTools baseline, then separately inspect seeks',
            'input_path_saved':False,'token_saved':False,'stock_iina_modified':False,
            'duration_s':ns.seconds,'output_fps':60,'mock_video':bool(ns.mock_video),
            'actual_first_frame_latency_measured':False,
            'video_frame_visibility_measured':False,
            'buffer_monitor':'read-only mpv diagnostic properties; properties may be unsupported or unavailable',
            'video_segment_seconds':ns.video_segment_seconds,'audio_segment_seconds':4,
            'seek_lane_policy':ns.seek_lane_policy,'seek_lane_reserved_test':ns.seek_lane_policy=='reserved',
            'seek_lane_dynamic_priority_test':ns.seek_lane_policy=='dynamic',
            'adjacent_prewarm_enabled':ns.warm_next=='on',
            'adjacent_prewarm_policy':'optional_parallel_60ms_target_headstart' if ns.warm_next=='on' else 'off_2M_baseline',
            'short_video_segments_experimental':True,
            'fps_audit_enabled':True,
            'steady_motion_audit_enabled':True,'sustained_60s_certificate_enabled':True,
            'baseline_protected':'2R 2M-shared 2-slot, 2-second real MVTools 60fps, 4-second AAC, 12-second cache, parallel off',
            'quality_warning':'Output 60fps is not proof of 60 unique perceived frames or physical screen timing. Real motion quality must be judged on display.',
            'request_gating_used':False,'video_requests_blocked_on_playhead':False,
            'config_permissions_expected':['network-request','show-osd','file-system'],
            'configuration_verified_in_real_iina':False,
            'success_exit':False,'handshake_timeout':False,'safety_abort':False,'cache_profile_effective':None}
    report['source_avg_frame_rate']=str(metadata_fps)
    report['source_avg_frame_rate_fps']=round(float(metadata_fps),5)
    report['source_video']=source_info
    report['user_protocol']='Do not seek until video playhead reaches at least 01:20; 60s verified continuous natural-play requires actual samples. Then seeks 03:15,00:30,04:00 and Return once.'
    report['fps_audit_interpretation']='Player FPS metadata, encoded timestamps and content differences are distinct from real screen presentation FPS.'
    token=secrets.token_hex(16)
    scratch_parent=ns.bridge_ready_file.parent if ns.bridge_ready_file else None
    with tempfile.TemporaryDirectory(prefix='media-' if scratch_parent else 'iina-motion-2s-',dir=scratch_parent) as tmp:
        root=Path(tmp)
        if ns.bridge_stop_file and ns.bridge_stop_file.is_file():
            return 0
        audio_manager=None if native_track else (LongAudio if bridge_mode and ns.seconds > 300 else SinglePassAudio)(
            src,root,ffmpeg,ffprobe,ns.seconds,audio_map)
        if ns.bridge_stop_file and ns.bridge_stop_file.is_file():
            return 0
        engine=SeekTimelineEngine(src,root,ffmpeg,ffprobe,vspipe,ffms_env(),fps,0,ns.seconds,True,
                  width=(min(320,int(meta.get('width') or 320)) if ns.mock_video else width),
                  cache_mib=ns.cache_mib,budget=ns.budget,seek_strategy='fast',mock_video=ns.mock_video)
        if bridge_mode and meta.get('pix_fmt')=='yuv420p':
            engine.enable_raw_input(meta['width'],meta['height'])
        engine.pts_video=pts_video
        engine.verify_cfr=bridge_mode and not pts_video
        if native_track:
            try:
                watcher_done=threading.Event()
                def interrupt_native():
                    while not watcher_done.wait(.10):
                        if ns.bridge_stop_file.is_file():
                            engine.close()
                            return
                threading.Thread(target=interrupt_native,daemon=True,name='motion-native-stop').start()
                if ns.indexed_video:
                    engine.cache_limit=64*1024*1024
                    serve_indexed(engine,ns.bridge_ready_file,ns.bridge_stop_file,ns.native_cursor,
                                  ns.bridge_max_wall_s,ns.start_at,duration)
                else:
                    serve_windows(engine,ns.bridge_ready_file,ns.bridge_stop_file,ns.native_cursor,
                                  ns.bridge_max_wall_s,ns.seconds,smooth=ns.smooth_playback)
                return 0
            finally:
                watcher_done.set()
                engine.close()
        engine.configure_lane_policy(ns.seek_lane_policy)
        engine.configure_seek_adjacent(ns.warm_next=='on')
        engine.interactive_seek=bool(ns.bridge_ready_file)
        if isinstance(audio_manager,LongAudio):
            audio_manager.attach(engine)
        adaptive=(AdaptiveVideo(engine,ns.start_at)
                  if bridge_mode and ns.adaptive_fps and not pts_video and AdaptiveVideo.supported(meta,fps,width) else None)
        engine.adaptive_video=adaptive
        stage('first_av')

        def record_timeline_failure(error):
            source_info.update(supported=False,reason=str(error))
            if ns.bridge_ready_file:
                info=ns.bridge_ready_file.with_name('source-info.json')
                info.write_text(json.dumps(source_info))

        def prepare_at(position, parallel=True):
            video_index=min(engine.count-1, int(position // ns.video_segment_seconds))
            audio_index=int(position // 4)
            timing={}

            def fetch_audio():
                began=time.monotonic()
                if isinstance(audio_manager,LongAudio):
                    audio_path=root/'startup-audio.ts'
                    audio_path.write_bytes(audio_manager.read(audio_index,urgent=True))
                else:
                    audio_path=audio_manager.get(audio_index)
                timing['first_audio_s']=round(time.monotonic()-began,4)
                return audio_path

            def fetch_video():
                began=time.monotonic()
                if adaptive:
                    data,mode=adaptive.read(video_index,initial_position=position)
                    path=root/'startup-adaptive.ts'
                    path.write_bytes(data)
                else:
                    try:
                        path=engine.process_segment(video_index,'startup')
                    except TimelineError as error:
                        record_timeline_failure(error)
                        raise
                    mode='motion'
                timing['first_video_s']=round(time.monotonic()-began,4)
                return path,mode

            if parallel and isinstance(audio_manager,LongAudio):
                with ThreadPoolExecutor(max_workers=1,thread_name_prefix='motion-start-aac') as pool:
                    audio_future=pool.submit(fetch_audio)
                    video,mode=fetch_video()
                    audio_path=audio_future.result()
            else:
                video,mode=fetch_video()
                audio_path=fetch_audio()

            began=time.monotonic()
            if mode=='motion':
                check_stream(ffprobe,video,False)
            va=get_stream_start(ffprobe,video,'v:0')
            aa=get_stream_start(ffprobe,audio_path,'a:0')
            video_start=video_index*ns.video_segment_seconds
            audio_start=audio_index*4
            delta=aa-va-(audio_start-video_start) if va is not None and aa is not None else None
            if delta is None or abs(delta)>.065:
                raise RuntimeError('첫 A/V 타임스탬프 불일치')
            timing['av_validation_s']=round(time.monotonic()-began,4)
            return {'from_s':max(video_start,audio_start),
                    'until_s':min(video_start+ns.video_segment_seconds,audio_start+4,ns.seconds),
                    'av_delta_s':round(delta,5), 'timing':timing,'video_mode':mode}

        if ns.bridge_media_check:
            try:
                prepared=prepare_at(ns.start_at)
                report['first_av_delta_s']=prepared['av_delta_s']
                report['startup_timing']={**prepared['timing'],'ffprobe_s':analysis_s,
                                          'source_analysis_start_s':analysis_start_s,
                                          'worker_to_prepared_s':round(time.monotonic()-worker_started,4)}
                report['checked_video_segment']=int(ns.start_at // ns.video_segment_seconds)
                from frame_cadence_audit import audit_generated_segments
                report['frame_cadence_audit']=audit_generated_segments(root,ffmpeg,ffprobe,2,[{'to_s':ns.start_at}])
                report['audio']=audio_manager.snapshot()
                report['video']=engine.snapshot()
                report['success_exit']=True
                (out/'bridge-media-check.json').write_text(json.dumps(report,ensure_ascii=False,indent=2))
                return 0
            finally:
                if isinstance(audio_manager,LongAudio):
                    audio_manager.close()
                engine.close()
                if adaptive:
                    adaptive.close()
        telemetry=BufferTelemetry(engine)
        engine.telemetry=telemetry
        try:
            srv=LocalStreamServer(('127.0.0.1',0),CacheHandler)
        except PermissionError as exc:
            raise RuntimeError('bridge_loopback_unavailable') from exc
        srv.authenticated_stream=bridge_mode
        srv.prepare_at=prepare_at
        srv.prepare_lock=threading.Lock()
        srv.prepare_count=0
        srv.entry_offset=0
        srv.engine=engine;srv.has_audio=True;srv.master=make_master(True)
        srv.audio_manager=audio_manager;srv.audio_playlist=audio_manager.playlist()
        srv.audio_strategy=('On-demand 32s AAC with atomic 4s fragment publication'
                            if isinstance(audio_manager,LongAudio) else 'R3.2-B single continuous AAC encoder')
        srv.telemetry=telemetry;srv.telemetry_token=token
        th=threading.Thread(target=srv.serve_forever,daemon=True);th.start()
        base=f'http://127.0.0.1:{srv.server_address[1]}/'
        if bridge_mode:
            base += f's/{token}/'
        url=base+'master.m3u8'+('' if bridge_mode else '?token='+token)
        finished=threading.Event()

        def interrupt_startup():
            while not finished.wait(0.1):
                if ns.bridge_stop_file.is_file():
                    engine.close()
                    return

        if ns.bridge_stop_file:
            threading.Thread(target=interrupt_startup,daemon=True,name='motion-stop').start()
        try:
            if not bridge_mode:
                with urllib.request.urlopen(url,timeout=10) as u:
                    assert b'#EXT-X-STREAM-INF' in u.read()
                with urllib.request.urlopen(base+'seg_00000.ts',timeout=135) as u:
                    assert u.read(1)==b'\x47'
                with urllib.request.urlopen(base+'audio_00000.ts',timeout=10) as u:
                    assert u.read(1)==b'\x47'
            try:
                prepared=prepare_at(ns.start_at,parallel=bridge_mode)
            except (OSError, RuntimeError, subprocess.TimeoutExpired):
                if ns.bridge_stop_file and ns.bridge_stop_file.is_file():
                    return 0
                raise
            if ns.bridge_stop_file and ns.bridge_stop_file.is_file():
                return 0
            srv.entry_offset=prepared['from_s']
            report['initial_prepare_s']=round(time.monotonic()-start,3)
            report['first_av_delta_s']=prepared['av_delta_s']
            report['startup_timing']={**prepared['timing'],'ffprobe_s':analysis_s,
                                          'source_analysis_start_s':analysis_start_s,
                                          'worker_to_prepared_s':round(time.monotonic()-worker_started,4)}
            print(f'[2U STARTUP] 첫 영상 + 오디오 준비 {report["initial_prepare_s"]:.2f}s / 시작 차이 {report["first_av_delta_s"]:.5f}s',flush=True)
            print('[2U] 필수 플러그인: Motion 2U Sustained Playback v0.4.6 (2T v0.4.5에서 업데이트)')
            print('[2U] 2H의 HTTP 503 게이트 없음. %s; 영상 조각=%ds, AAC 조각=4s.'%(('합성 모의 프레임(개발 검사 전용)' if ns.mock_video else '실제 MVTools 보간만 생성'),ns.video_segment_seconds))
            print('[2U] 목표 mpv file-local cache=yes, cache-secs=12, max-bytes=32MiB, readahead=2s, hysteresis=3s.')
            print('[2U] 2M 기준선 기본: 공유 2슬롯 / 병렬 다음 구간 준비=%s (A/B: --parallel)'%ns.warm_next)
            print('[2U] 재생 위치보다 40초 이상 앞선 HTTP 구간 4개가 10초 내 요청되면 고부하 방지 자동 중단.')
            if ns.smoke:
                try:
                    urllib.request.urlopen(base+'motion2e?token=invalid&pos=6&cfg=hook_ok',timeout=5)
                    raise AssertionError('invalid token accepted')
                except urllib.error.HTTPError as e:
                    assert e.code==403
                with urllib.request.urlopen(base+f'motion2e?token={token}&pos=2&cfg=hook_ok&cfgnote=smoke',timeout=5) as u:
                    assert u.status==200
                with urllib.request.urlopen(base+'seg_00002.ts',timeout=90) as u:
                    assert u.status==200 and u.read(1)==b'\x47'
                with urllib.request.urlopen(base+'audio_00002.ts',timeout=10) as u:
                    assert u.status==200 and u.read(1)==b'\x47'
                with urllib.request.urlopen(base+'seg_00003.ts',timeout=90) as u:
                    assert u.status==200
                # No 503 when sufficiently far: while mock takes cheap frame dup for test,
                # all true production segments are constrained to MVTools only.
                with urllib.request.urlopen(base+'seg_00030.ts',timeout=90) as u:
                    assert u.status==200 and u.read(1)==b'\x47'
                assert telemetry.config_snapshot()['reported_profile']=='hook_ok'
                assert not engine.runaway_event.is_set()
                # 6s joint HLS decode crosses three 2s video segments and two 4s audio segments.
                with urllib.request.urlopen(base+f'motion2e?token={token}&pos=0&cfg=hook_ok',timeout=5) as u:
                    assert u.status==200
                p=subprocess.run([ffmpeg,'-hide_banner','-v','error','-nostdin','-i',url,
                    '-t','6','-map','0:v:0','-map','0:a:0','-f','null','-'],
                    capture_output=True,text=True,timeout=120)
                if p.returncode:raise RuntimeError('HLS A/V decode failed: '+p.stderr[-600:])
                report['smoke_result']='HTTP 200, invalid token rejection, telemetry recording, 6s HLS A/V decode crossing mismatched video/audio segment boundaries; MOCK video only (no real MVTools or IINA runtime)'
                print('[2U SMOKE OK] 모든 영상 GET 200, 플러그인 상태 수신, HLS A/V 디코딩 (합성 모의 영상)',flush=True)
            elif ns.bridge_ready_file is not None:
                # Integration preview: headless server for explicit IINA sidebar action.
                # The source and token are not written into the measurement report.
                if ns.bridge_stop_file is None:raise RuntimeError('bridge stop control required')
                target=ns.bridge_ready_file
                target.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
                status={'ready':True,'url':url,'pid':os.getpid(),'version':'2W.4','duration_s':ns.seconds,
                        'prepared':prepared,'timing':report['startup_timing'],'entry_manifest':True,'adaptive':bool(adaptive)}
                temporary=target.with_suffix('.temporary')
                temporary.write_text(json.dumps(status,ensure_ascii=False),encoding='utf-8')
                temporary.chmod(0o600)
                os.replace(temporary,target)
                print('[2U BRIDGE] URL supplied to private manager. Waiting for explicit IINA stop.',flush=True)
                deadline=time.monotonic()+min(max(120,ns.bridge_max_wall_s),86400)
                handshake_deadline=time.monotonic()+45
                while True:
                    if ns.bridge_stop_file.is_file():
                        report['bridge_stop_reason']='requested_by_user'
                        break
                    if engine.runaway_event.is_set():
                        report['safety_abort']=True
                        report['bridge_stop_reason']='safety_guard'
                        return 4
                    if not telemetry.sample_count and time.monotonic()>handshake_deadline:
                        report['handshake_timeout']=True
                        report['bridge_stop_reason']='plugin_did_not_connect'
                        return 3
                    with telemetry.lock:
                        last_contact=telemetry.last_received_monotonic
                    if last_contact is not None and time.monotonic()-last_contact>45:
                        report['bridge_stop_reason']='player_disconnected'
                        break
                    if time.monotonic()>deadline:
                        report['bridge_stop_reason']='maximum_session_time'
                        break
                    time.sleep(.2)
                report['success_exit']=True
                report['bridge_playback_confirmed']=bool(telemetry.sample_count)
            else:
                if platform.system()=='Darwin' and not ns.no_open:
                    with contextlib.suppress(Exception):subprocess.run(['pbcopy'],input=url,text=True,capture_output=True,timeout=5)
                    if Path('/Applications/IINA.app').is_dir():
                        p=subprocess.run(['open','-a','/Applications/IINA.app',url],capture_output=True,text=True,timeout=15)
                        print('[2U IINA 열기]', '요청됨' if p.returncode==0 else '수동 열기 필요',flush=True)
                print('[2U URL] 클립보드 복사. 안 열리면 IINA → URL 열기 → 붙여넣기')
                print('[2U 통신 확인] 최대 12초. 위치 통신이 없으면 중단; 캐시 설정 실패는 진단만 계속.',flush=True)
                t0=time.monotonic()
                while time.monotonic()-t0<12:
                    if engine.runaway_event.is_set():
                        report['safety_abort']=True
                        print('[2U 안전 중단] 연결 확인 도중 선행 요청 과다 감지.',flush=True)
                        return 4
                    if telemetry.sample_count:
                        # Allow later hooks to run, but do not require settings to succeed.
                        time.sleep(1.0)
                        break
                    time.sleep(.25)
                status=telemetry.config_snapshot()['reported_profile']
                if not telemetry.sample_count:
                    report['handshake_timeout']=True
                    print('[2U 중단] 위치 보고가 12초 동안 없어 연결 확인 실패.',flush=True)
                    print('    플러그인 v0.4.5 설치/활성화, IINA 완전 종료 후 다시 실행 필요.',flush=True)
                    return 3
                print(f'[2U 플러그인 확인] 위치 보고={telemetry.sample_count} / cfg={status}',flush=True)
                print('[2U 설정 상태] '+telemetry.config_snapshot()['profile_note'],flush=True)
                print('[2U 설정 상세 보고] '+str(len(telemetry.config_snapshot()['stage_reports']))+'개 단계 수신',flush=True)
                if status not in ('hook_ok','hook_verified'):
                    print('[2U 진단 계속] 파일별 캐시 설정 미확인. 효과를 가정하지 않으며, 먼 요청 폭증 시 즉시 안전 종료.',flush=True)
                else:
                    print('[2U 진단 계속] 60fps 메타정보 외 출력 PTS/프레임 변화·mpv 디스플레이 값도 측정합니다.',flush=True)
                if not wait_for_test(engine,telemetry):
                    report['safety_abort']=True
                    return 4
            report['success_exit']=True
            print('[2U PREWARM CONFIG] shared-2-slots=%s, parallel-next=%s'%(ns.seek_lane_policy=='shared',ns.warm_next),flush=True)
            print('[2U RESULT] 위치 보고=%d / MVTools=%d / 복제=%d / 40초초과 선행요청=%d / 안전중단=%s'%(
                telemetry.sample_count,len(engine.mvtools_indices),engine.fast_encodes,
                len(engine.far_ahead_unique),engine.runaway_event.is_set()),flush=True)
            dd=telemetry.diagnostics_snapshot()
            sk=telemetry.seek_request_classification(engine)
            print('[2U PLAYER] 버퍼링 관측=%d회 (%.2fs), 프레임 드롭 속성 응답=%d/%d, 탐색 선행요청 재분류=%d건'%(
                dd['cache_wait_count'],dd['cache_wait_observed_seconds'],
                dd['coverage']['drops'],dd['samples_recorded'],
                sk['likely_seek_anticipation_count']),flush=True)
            tl=seek_timeline_report(telemetry,engine)
            for s in tl['seek_events']:
                print('[2U SEEK] target=%.2fs / video-ready=%s / HTTP-ready=%s / playhead-resume=%s'%(s['target_s'],s['first_segment_ready_from_seek_s'],s['first_http_response_prepared_from_seek_s'],s['first_playhead_progress_from_seek_s']),flush=True)
            return 0
        finally:
            finished.set()
            engine.finish_observation()
            if isinstance(audio_manager,LongAudio):
                audio_manager.close()
            engine.close();srv.shutdown();srv.server_close();th.join(timeout=3)
            if adaptive:
                adaptive.close()
                report['adaptive']=adaptive.snapshot()
            report['elapsed_s']=round(time.monotonic()-start,3)
            report['telemetry']=telemetry.snapshot(list(engine.request_events))
            report['playback_diagnostics']=telemetry.diagnostics_snapshot()
            try:
                from steady_playback_audit import steady_playback_audit
                from sustain_certificate import sustain_certificate
                with telemetry.lock:
                    diagnostic_samples=list(telemetry.diag_samples)
                    detected_jumps=list(telemetry.jumps)
                report['steady_playback_audit']=steady_playback_audit(diagnostic_samples,detected_jumps)
                report['sustained_60s_certificate']=sustain_certificate(diagnostic_samples,detected_jumps, target_s=60.0)
            except Exception as exc:
                report['steady_playback_audit']={'status':'failed','error_type':type(exc).__name__}
                report['sustained_60s_certificate']={'status':'failed','error_type':type(exc).__name__}
            c=report.get('sustained_60s_certificate',{})
            print('[2U 60초 자연 재생 판정] '+str(c.get('status','unavailable'))+' / 연속 관측 '+str(c.get('longest_run_wall_s',0))+'초 / 기준 60초',flush=True)
            report['seek_timeline_2s']=seek_timeline_report(telemetry,engine)
            report['work_timing']=engine.work_timing_snapshot()
            report['seek_request_classification']=telemetry.seek_request_classification(engine)
            report['plugin_config']=telemetry.config_snapshot()
            report['configuration_verified_in_real_iina']=any(s['verified']==5 for s in report['plugin_config']['stage_reports'])
            report['cache_profile_effective']='unverified'  # Check real IINA request distance AND user video/seek experience.
            report['video']=engine.snapshot()
            report['cache_probe']=report['video']['cache_probe_2s']
            report['audio']=audio_manager.snapshot()
            report['safety_abort']=bool(report['safety_abort'] or engine.runaway_event.is_set())
            if report['success_exit'] and not ns.smoke:
                print('[2U FRAME AUDIT] 임시 영상 조각의 인코딩 프레임·PTS·변화량만 검사합니다.',flush=True)
                try:
                    from frame_cadence_audit import audit_generated_segments
                    with telemetry.lock:completed_jumps=list(telemetry.jumps)
                    report['frame_cadence_audit']=audit_generated_segments(root,ffmpeg,ffprobe,ns.video_segment_seconds,completed_jumps)
                    valid=sum(x['status']=='ok' for x in report['frame_cadence_audit']['sampled_segments'])
                    print('[2U FRAME AUDIT] 샘플 분석 %d개 / 화면 표시 60fps 여부는 별도 확인 필요'%valid,flush=True)
                except Exception as exc:
                    report['frame_cadence_audit']={'status':'failed','error_type':type(exc).__name__}
                    print('[2U FRAME AUDIT] 진단 실패: %s (기존 재생 결과는 보존)'%type(exc).__name__,flush=True)
            else:
                report['frame_cadence_audit']={'status':'skipped', 'reason':'session_incomplete_or_synthetic_smoke'}
            (out/'2U_측정결과.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
            print('[2U 결과 저장]',out/'2U_측정결과.json',flush=True)
            if ns.bridge_ready_file is not None:
                # Temporary auth URL must not remain on disk after server shutdown.
                with contextlib.suppress(OSError):ns.bridge_ready_file.unlink(missing_ok=True)
                with contextlib.suppress(OSError):ns.bridge_stop_file.unlink(missing_ok=True)
            print('[2U 정리] 원본/IINA.app 변경 없음',flush=True)

def main():
    ap=argparse.ArgumentParser(description='IINA Motion 2U 60fps quality and frame cadence audit with 2M shared baseline')
    ap.add_argument('--input',type=Path)
    ap.add_argument('--seconds',type=int,default=300)
    ap.add_argument('--output-dir',type=Path)
    ap.add_argument('--cache-mib',type=int,default=256)
    ap.add_argument('--video-segment-seconds',type=int,choices=(2,4),default=2)
    ap.add_argument('--seek-lane-policy',choices=('dynamic','reserved','shared'),default='shared')
    ap.add_argument('--warm-next',choices=('on','off'),default='off')
    ap.add_argument('--budget',type=int,default=100)
    ap.add_argument('--bridge-ready-file',type=Path)
    ap.add_argument('--bridge-stop-file',type=Path)
    ap.add_argument('--bridge-max-wall-s',type=int,default=480)
    ap.add_argument('--no-open',action='store_true')
    ap.add_argument('--start-at',type=float,default=0)
    ap.add_argument('--audio-stream-index',type=int)
    ap.add_argument('--adaptive-fps',action='store_true')
    ap.add_argument('--original-first',action='store_true')
    ap.add_argument('--indexed-video',action='store_true')
    ap.add_argument('--smooth-playback',action='store_true')
    ap.add_argument('--native-cursor',type=Path)
    ap.add_argument('--bridge-media-check',action='store_true')
    ap.add_argument('--source-cadence-cache',type=Path)
    ap.add_argument('--mock-video',action='store_true')
    ap.add_argument('--smoke',action='store_true')
    args=ap.parse_args()
    if (args.bridge_ready_file or args.bridge_media_check) and (args.mock_video or args.smoke):
        ap.error('bridge requires genuine MVTools')
    if args.original_first and (not args.bridge_ready_file or not args.bridge_stop_file or not args.native_cursor):
        ap.error('original-first requires private bridge control files')
    if args.smooth_playback and not args.original_first:
        ap.error('smooth playback requires original-first')
    if args.indexed_video and (not args.original_first or args.adaptive_fps or
                               args.video_segment_seconds!=2 or args.mock_video):
        ap.error('indexed video requires original-first 2-second MVTools segments')
    if args.seconds!=300:ap.error('2U은 5분 고정 시험입니다')
    try:return run(args)
    except KeyboardInterrupt:
        print('[2U] 사용자 중단',flush=True);return 130
    except Exception:
        import traceback;traceback.print_exc();return 1
    finally:
        if args.bridge_ready_file:
            session_dir=args.bridge_ready_file.parent
            config=session_dir/'vs-config'
            if (re.fullmatch(r'[0-9a-f]{24}',session_dir.name) and
                    os.environ.get('XDG_CONFIG_HOME')==str(config)):
                shutil.rmtree(config,ignore_errors=True)
                if args.bridge_stop_file:
                    with contextlib.suppress(OSError):args.bridge_stop_file.unlink(missing_ok=True)

if __name__=='__main__':sys.exit(main())
