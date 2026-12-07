#!/usr/bin/env python3
"""AAC segment encoding and continuity checks."""
from __future__ import annotations
import json
import math
from pathlib import Path
import subprocess
import time

SEG_SECONDS=4


def packet_edges(ffprobe: str, file: Path):
    p=subprocess.run([ffprobe,'-v','error','-select_streams','a:0',
        '-show_entries','packet=pts_time,duration_time','-of','json',str(file)],
        capture_output=True,text=True,timeout=25)
    if p.returncode:
        return {'error':p.stderr[-300:]}
    try:
        packets=json.loads(p.stdout)['packets']
        packets=[(float(x['pts_time']),float(x.get('duration_time') or 0)) for x in packets if 'pts_time' in x]
        if not packets:return {'error':'no packets'}
        return {'first_pts':round(packets[0][0],6),'last_end_pts':round(packets[-1][0]+packets[-1][1],6),
                'packets':len(packets)}
    except (KeyError,TypeError,ValueError) as e:
        return {'error':str(e)}


def check_audio(ffprobe: str, file: Path):
    p=subprocess.run([ffprobe,'-v','error','-select_streams','a:0',
        '-show_entries','stream=codec_name,sample_rate,channels,start_time',
        '-of','json',str(file)],capture_output=True,text=True,timeout=30)
    if p.returncode:raise RuntimeError('ffprobe audio failed: '+p.stderr[-300:])
    o=json.loads(p.stdout)
    streams=o.get('streams') or []
    if not streams or streams[0].get('codec_name')!='aac':
        raise RuntimeError('Expected AAC audio in '+str(file))
    return streams[0]


def build_continuous(ffmpeg,ffprobe,source,root,duration,audio_map='0:a:0'):
    """Exactly one FFmpeg/AAC invocation for B, HLS on one continuous clock."""
    temp=root/'B_continuous'
    temp.mkdir(parents=True,exist_ok=True)
    cmd=[ffmpeg,'-hide_banner','-nostdin','-y','-v','error',
         '-i',str(source),'-map',audio_map,'-vn',
         '-af',f'aresample=async=1:first_pts=0,atrim=duration={duration:.6f},asetpts=PTS-STARTPTS',
         '-ar','48000','-ac','2','-c:a','aac','-b:a','160k','-t',f'{duration:.6f}',
         '-muxdelay','0','-muxpreload','0','-output_ts_offset','0',
         '-f','hls','-hls_time',str(SEG_SECONDS),'-hls_list_size','0',
         '-hls_playlist_type','vod','-hls_segment_type','mpegts',
         '-hls_segment_filename',str(temp/'part_%05d.ts'),str(temp/'raw_playlist.m3u8')]
    t0=time.monotonic()
    res=subprocess.run(cmd,capture_output=True,text=True,timeout=180)
    if res.returncode or not (temp/'raw_playlist.m3u8').exists():
        raise RuntimeError('B single-encoder ffmpeg failed: '+res.stderr[-1000:])
    n=math.ceil(duration/SEG_SECONDS)
    parts=sorted(temp.glob('part_*.ts'))
    if len(parts)<n:
        raise RuntimeError(f'B: expected at least {n} segments, got {len(parts)}: '+res.stderr[-250:])
    for i in range(n):
        source_part=temp/f'part_{i:05d}.ts'
        if not source_part.exists():raise RuntimeError(f'B: segment #{i} missing')
        source_part.rename(root/f'b_{i:05d}.ts')
    # Format a VOD playlist with exactly the same nominal 4 s slots as A.
    # Residual AAC padding after the last requested segment is intentionally omitted.
    lines=['#EXTM3U','#EXT-X-VERSION:3','#EXT-X-TARGETDURATION:4',
           '#EXT-X-MEDIA-SEQUENCE:0','#EXT-X-PLAYLIST-TYPE:VOD']
    for i in range(n):
        lines+= [f'#EXTINF:{min(SEG_SECONDS,duration-i*SEG_SECONDS):.3f},',f'b_{i:05d}.ts']
    lines.append('#EXT-X-ENDLIST')
    (root/'b.m3u8').write_text('\n'.join(lines)+'\n',encoding='utf-8')
    return {'elapsed_s':round(time.monotonic()-t0,3),'encoder_passes':1,
            'segments_written':n,'extra_tail_segments_ignored':len(parts)-n,
            'audio_codec':check_audio(ffprobe,root/'b_00000.ts')}


def seam_audit(ffprobe,root,prefix,seconds_to_check):
    entries=[]
    for boundary in seconds_to_check:
        i=boundary//SEG_SECONDS
        left=root/f'{prefix}_{i-1:05d}.ts'
        right=root/f'{prefix}_{i:05d}.ts'
        if not (left.is_file() and right.is_file()):continue
        l=packet_edges(ffprobe,left)
        r=packet_edges(ffprobe,right)
        entry={'boundary_s':boundary,'left':l,'right':r}
        if 'last_end_pts' in l and 'first_pts' in r:
            entry['packet_boundary_gap_ms']=round((r['first_pts']-l['last_end_pts'])*1000,3)
        entries.append(entry)
    return entries
