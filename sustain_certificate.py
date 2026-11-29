"""Conservative 60-second consecutive *player-position* audit.
No source paths, raw media, hashes or tokens stored. This is not physical display FPS.
"""
from __future__ import annotations
from math import isfinite


def sustain_certificate(samples, jumps, target_s=60.0):
    if not (0 < target_s <= 300):
        raise ValueError('unsupported target')
    valid=sorted((s for s in samples if isinstance(s,dict)
                  and type(s.get('at_s')) in (float,int)
                  and type(s.get('position_s')) in (float,int)
                  and isfinite(s['at_s']) and isfinite(s['position_s'])),key=lambda s:s['at_s'])
    js=sorted((float(j['at_s']) for j in jumps if type(j.get('at_s')) in (float,int)
               and isfinite(j['at_s'])))
    first_seek=js[0] if js else None
    # Ignore startup transients, stop before first seek, and require actual continuous samples.
    filtered=[s for s in valid if s['at_s']>=4.0 and
              (first_seek is None or s['at_s']<first_seek-.5)]
    runs=[];cur=[]
    for s in filtered:
        excluded=bool(s.get('paused') or s.get('jump') or s.get('seeking'))
        if excluded:
            if len(cur)>=2:runs.append(cur)
            cur=[];continue
        if cur and (s['at_s']-cur[-1]['at_s']>2.0 or
                    s['at_s']<=cur[-1]['at_s'] or
                    s['position_s']+0.05<cur[-1]['position_s'] or
                    s['position_s']-cur[-1]['position_s']>3.0):
            if len(cur)>=2:runs.append(cur)
            cur=[]
        cur.append(s)
    if len(cur)>=2:runs.append(cur)
    longest=max(runs,key=lambda v:v[-1]['at_s']-v[0]['at_s']) if runs else []
    wall=longest[-1]['at_s']-longest[0]['at_s'] if longest else 0.0
    advanced=longest[-1]['position_s']-longest[0]['position_s'] if longest else 0.0
    ratio=advanced/wall if wall>0 else None
    cache_wait=sum(s.get('cache_wait') is True for s in longest)
    drops=[s['drops'] for s in longest if type(s.get('drops')) in (float,int)]
    holds=[]
    for a,b in zip(longest,longest[1:]):
        if b['at_s']-a['at_s']>=.45 and b['position_s']-a['position_s']<.06:
            holds.append(round(b['at_s']-a['at_s'],3))
    if wall+1e-9<target_s:
        status='insufficient_duration'
    elif ratio is None or not .97<=ratio<=1.03 or cache_wait or any(h>=.7 for h in holds):
        status='duration_met_with_playback_anomalies'
    else:
        status='player_position_stable_60s_observed'
    return {
       'status':status,'target_s':target_s,'first_seek_at_s':round(first_seek,3) if first_seek is not None else None,
       'longest_run_wall_s':round(wall,3),'longest_run_playhead_advance_s':round(advanced,3),
       'playhead_vs_wall_ratio':round(ratio,3) if ratio is not None else None,
       'sample_count':len(longest),'cache_wait_samples':cache_wait,
       'max_drop_counter':max(drops) if drops else None,
       'position_hold_intervals_s':holds,
       'duration_target_met':wall>=target_s,
       'physical_display_fps_measured':False,
       'notes':['A valid duration must come from consecutive actual mpv samples before first seek; no extrapolation.',
                'A clean mpv playhead is not proof of physical display timing or visual motion quality.',
                'One or more short microstutters may fall between diagnostic samples.',
                'No raw frames, original paths, timestamps tied to calendar time, or secret tokens are saved.']}
