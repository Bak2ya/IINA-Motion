"""Read-only summary of steady mpv playback, separate from intentional seeks.

Input is only the in-memory per-session diagnostic sample stream and seek events.
No raw frames, user media paths, request tokens or identifying data are stored.
Do not confuse playhead progress with the moment a frame actually reaches a display.
"""
from __future__ import annotations
from statistics import median
from math import isfinite


def steady_playback_audit(samples,jumps,min_window_s=6.0):
    samples=sorted([s for s in samples if isinstance(s,dict) and
                    isinstance(s.get('at_s'),(int,float)) and
                    isinstance(s.get('position_s'),(int,float)) and
                    isfinite(s['at_s']) and isfinite(s['position_s'])],key=lambda s:s['at_s'])
    jumps=sorted([j for j in jumps if isinstance(j.get('at_s'),(int,float))],key=lambda j:j['at_s'])
    if len(samples)<2:return {'status':'insufficient_samples','windows':[]}
    # Discard startup and five seconds after each seek. Avoid counting the seek itself as a stall.
    begins=[max(samples[0]['at_s']+3.0,4.0)]+[j['at_s']+5.0 for j in jumps]
    ends=[j['at_s']-0.75 for j in jumps]+[samples[-1]['at_s']]
    out=[]
    for i,(begin,end) in enumerate(zip(begins,ends)):
        if end-begin<min_window_s:continue
        eligible=[s for s in samples if begin<=s['at_s']<=end and not s.get('paused',False) and
                  not s.get('jump',False) and s.get('seeking') is not True]
        if len(eligible)<3:continue
        wall=eligible[-1]['at_s']-eligible[0]['at_s']
        if wall<min_window_s:continue
        pairs=[(a,b) for a,b in zip(eligible,eligible[1:]) if 0<b['at_s']-a['at_s']<=2.0]
        spans=[];start=None;last=None
        for a,b in pairs:
            unchanged=abs(b['position_s']-a['position_s'])<0.06
            if unchanged:
                if start is None:start=a['at_s']
                last=b['at_s']
            elif start is not None:
                if last-start>=.7:spans.append(round(last-start,3))
                start=None;last=None
        if start is not None and last-start>=.7:spans.append(round(last-start,3))
        cache_values=[s['cache_s'] for s in eligible if isinstance(s.get('cache_s'),(int,float))]
        drops=[s['drops'] for s in eligible if isinstance(s.get('drops'),(int,float))]
        out.append({'window':'before_first_seek' if i==0 else 'after_seek_'+str(i),
                    'from_s':round(eligible[0]['at_s'],3),
                    'to_s':round(eligible[-1]['at_s'],3),
                    'observed_wall_s':round(wall,3),
                    'playhead_advance_s':round(eligible[-1]['position_s']-eligible[0]['position_s'],3),
                    'playhead_vs_wall_ratio':round((eligible[-1]['position_s']-eligible[0]['position_s'])/wall,3),
                    'sample_count':len(eligible),
                    'reported_cache_wait_samples':sum(s.get('cache_wait') is True for s in eligible),
                    'cache_duration_s_median':round(median(cache_values),3) if cache_values else None,
                    'cache_duration_s_min':round(min(cache_values),3) if cache_values else None,
                    'max_frame_drop_counter':max(drops) if drops else None,
                    'suspected_non_seek_playhead_holds_s':spans})
    return {'status':'completed','windows':out,
            'natural_playback_window_observed_s':next((x['observed_wall_s'] for x in out if x['window']=='before_first_seek'),0),
            'notes':['No actual video frame presentation timestamps measured',
                     'Sample cadence (~0.85s outside seeks) can miss short microstutters',
                     'A playhead hold can be cache, pause or other decoder behavior and is not necessarily proof of visible judder',
                     'Frame-drop counters may reset on seek; maxima are window-specific',
                     'Source paths, raw frames, frame hashes and URL tokens are not saved']}
