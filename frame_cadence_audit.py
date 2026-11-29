"""Post-run, privacy-preserving sample audit of cached 60fps HLS video.

Only reads locally generated TS files; never reads/writes original media or
stores raw frames, frame hashes, paths, or filenames in results. This audits
encoded timestamps and near-identical luminance, NOT physical display timing.
"""
from __future__ import annotations
import json,math,subprocess,time,zlib
from pathlib import Path


def _run(argv, timeout):
    return subprocess.run(argv,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                          timeout=timeout,check=True).stdout


def analyze_segment(path:Path, ffmpeg:str, ffprobe:str, segment_seconds=2, return_edges=False):
    # MPEG-TS timestamps can have an arbitrary leading offset: only differences matter.
    raw=_run([ffprobe,'-v','error','-select_streams','v:0','-show_frames',
              '-show_entries','frame=best_effort_timestamp_time','-of','json',str(path)],10)
    frames=json.loads(raw).get('frames',[])
    pts=[]
    for f in frames:
        try:
            t=float(f['best_effort_timestamp_time'])
            if math.isfinite(t):pts.append(t)
        except (KeyError,ValueError,TypeError):pass
    periods=[(b-a)*1000 for a,b in zip(pts,pts[1:])]
    expected_period_ms=1000/60
    # 96x54 grayscale is intentionally only a crude, quick content fingerprint.
    width,height=96,54
    data=_run([ffmpeg,'-hide_banner','-nostdin','-loglevel','error','-i',str(path),
              '-map','0:v:0','-an','-vf',f'scale={width}:{height}:flags=fast_bilinear,format=gray',
              '-pix_fmt','gray','-f','rawvideo','pipe:1'],15)
    size=width*height
    count=len(data)//size
    if len(data)%size or count<2:raise RuntimeError('unexpected decoded frame count')
    exact=0; near=0; differences=[]
    prev=memoryview(data)[:size]
    for n in range(1,count):
        cur=memoryview(data)[n*size:(n+1)*size]
        if zlib.crc32(cur)==zlib.crc32(prev):exact+=1
        diff=sum(abs(a-b) for a,b in zip(cur,prev))/size
        differences.append(diff)
        if diff<.35:near+=1
        prev=cur
    summary={'decoded_frames':count,'pts_frames':len(pts),
            'expected_frames':round(segment_seconds*60),
            'measured_pts_rate_fps':round(1000/(sum(periods)/len(periods)),3) if periods else None,
            'max_abs_pts_step_error_ms':round(max((abs(x-expected_period_ms) for x in periods),default=0),3),
            'nonpositive_pts_steps':sum(x<=0 for x in periods),
            'non60_pts_steps_over_2ms':sum(abs(x-expected_period_ms)>2 for x in periods),
            'first_pts_s':round(pts[0],6) if pts else None,'last_pts_s':round(pts[-1],6) if pts else None,
            'adjacent_pixel_identical_pairs':exact,'adjacent_very_similar_pairs':near,
            'adjacent_pairs':len(differences),'avg_luma_change':round(sum(differences)/len(differences),3),
            'median_luma_change':round(sorted(differences)[len(differences)//2],3),
            'limit':'Still/scenes and codec artifacts may affect similarity; near-identical pairs alone do not prove failed interpolation.'}
    if return_edges:
        # Edges never leave memory: report contains only averaged pixel difference.
        return summary,(bytes(data[:size]),bytes(data[-size:]))
    return summary


def audit_generated_segments(root,ffmpeg,ffprobe,seconds,jumps,max_segments=10,max_total_seconds=40):
    started=time.monotonic()
    # Always audit startup continuity, then one/two segments around each seek.
    indices=[0,1]
    for j in jumps:
        target=float(j.get('to_s',0))
        seg=max(0,int(target//seconds))
        indices += [seg,seg+1]
    indices=list(dict.fromkeys(indices))[:max_segments]
    results=[];edges={}
    for idx in indices:
        if time.monotonic()-started>max_total_seconds:break
        p=root/f'seg_{idx:05d}.ts'
        if not p.is_file():
            results.append({'segment':idx,'status':'not_cached_at_completion'})
            continue
        try:
            s,edge=analyze_segment(p,ffmpeg,ffprobe,seconds,return_edges=True)
            edges[idx]=edge
            results.append({'segment':idx,'status':'ok',**s})
        except Exception as e:
            results.append({'segment':idx,'status':'failed','error_type':type(e).__name__})
    pairs=[]
    good={r['segment']:r for r in results if r['status']=='ok'}
    for idx,a in good.items():
        b=good.get(idx+1)
        if not b or a['last_pts_s'] is None or b['first_pts_s'] is None:continue
        gap_ms=(b['first_pts_s']-a['last_pts_s'])*1000
        boundary_change=(sum(abs(x-y) for x,y in zip(edges[idx][1],edges[idx+1][0])) / len(edges[idx][1]))
        pairs.append({'left_segment':idx,'right_segment':idx+1,'boundary_luma_change':round(boundary_change,3),
                      'boundary_change_vs_within_median_ratio':round(boundary_change/max(.05,(a['median_luma_change']+b['median_luma_change'])/2),2),
                      'boundary_pts_gap_ms':round(gap_ms,3),
                      'boundary_deviation_from_16_667ms':round(gap_ms-1000/60,3)})
    return {'status':'completed','sampled_segments':results,'segment_boundaries':pairs,
            'elapsed_s':round(time.monotonic()-started,3),
            'notes':['Only generated, temporary, locally cached MPEG-TS segments sampled after user Return',
                     'Source file content, still frames, individual hashes, paths and source video are not saved',
                     'Encoded frame count/PTS and content differences cannot measure macOS physical screen presentation cadence',
                     'Motion interpolation quality must be evaluated on real moving scenes; static areas may contain similar frames',
                     'Large boundary luma differences may reflect a real scene cut, not necessarily a broken seam']}
