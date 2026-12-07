"""Export a small allowlisted diagnostic ZIP. Raw execution logs are never copied."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime
import errno
import http.client
import json
import math
import os
from pathlib import Path
import platform
import plistlib
import re
import statistics
import tempfile
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile

from motion_admin import dependencies, load_json
from frame_timeline import PTS_COUNTS, TIMELINE_REASONS

MEDIA_CODECS = {'h264','hevc','av1','vp8','vp9','mpeg4','mpeg2video','prores','theora','vc1','mjpeg','other'}
MEDIA_REASONS = {'unsupported_fps','unsupported_codec','unsupported_tracks','unsupported_pixel_format','unsupported_hdr','unsupported_performance',
                 'unsupported_resolution','unsupported_cadence','unsupported_duration','unsupported_position',
                 'missing_audio','audio_selection_unavailable','backend_error'} | TIMELINE_REASONS
PLUG_PHASES = {'checking','idle','preparing','playing','restoring','engine_preparing','source_analyzing','first_av','switching','failed','unsupported','in_use','source_rate','finished'}
PLAYER_ERRORS = {'bridge_not_installed','bridge_response_invalid','bridge_version_mismatch','python_missing',
                 'load_timeout','player_closed','audio_selection_changed','source_file_unavailable',
                 'subtitle_unavailable','cancelled','other_media_loaded','startup_target_moved','stream_load_failed',
                 'window_generation_failed','window_resource_limit','window_clock_mismatch',
                 'engine_disconnected','engine_unavailable','switch_failed','cache_wait','display_sync_unstable',
                 'backend_error'} | MEDIA_REASONS
NATIVE_FALLBACKS = {'completed','manual','track_changed','media_changed','seek','runway_end',
                    'engine_disconnected','engine_unavailable','switch_failed','cache_wait','display_sync_unstable',
                    'indexed_tail','indexed_unsafe_gap','indexed_starvation','indexed_seek_timeout',
                    'indexed_video_changed'}
ERROR_STAGES = {'preflight_executables','preflight_plugin_path','preflight_synthetic_input','preflight_vspipe',
                'preflight_vspipe_output','preflight_mux','preflight_probe','preflight_execution',
                'startup','runtime','bridge_runtime_preflight','backend_initialization','first_video_segment',
                'process_launch','checking_source','source_analyzed','audio_prepared','video_prepared',
                'hls_prepared','first_video_segment_failed','video_segment_failed','bridge_ready'}
VERSION = re.compile(r'(?:[0-9]{1,3}(?:\.[0-9]{1,4}){0,3}|2W\.[0-9]{1,3}|2YA\.v[0-9]{2})')
READY_URL = re.compile(r'http://127\.0\.0\.1:(\d{1,5})/s/([0-9a-f]{32})/master\.m3u8')
SENSITIVE = re.compile(r'https?://|smb://|file://|/(?:Users|Volumes|private|tmp|home)/|[a-f0-9]{24,}',re.I)
VIDEO_FIELDS = ('mvtools_indices_count','fast_seek_encodes','total_encodes','failed_count','re_encodes',
                'slow_segments','average_generate_s','cache_hits')
AUDIO_FIELDS = ('audio_requests','encoder_passes','cancelled_tails','window_cache_hits','window_cache_count','window_cache_bytes')
PLAYER_FIELDS = ('cache_s','prepared_video_s','drops','decoder_drops','display_fps','estimated_vf_fps','container_fps','avsync_s')
OUTPUT_COUNTERS = ('vo_drops','decoder_drops','vo_drops_delta','decoder_drops_delta',
                   'vo_delayed','mistimed','reconfigs','seeks','track','generation')
OUTPUT_RATES = ('estimated_fps','display_fps','vsync_fps','prepared_s',
                'audio_speed_correction','video_speed_correction')
OUTPUT_MODES = {
    'hwdec': {'no','videotoolbox','videotoolbox-copy','auto'},
    'codec': MEDIA_CODECS,
    'vo': {'libmpv','gpu','gpu-next'},
    'sync': {'audio','display-resample','display-tempo','display-resample-vdrop',
             'display-resample-desync','display-vdrop','display-adrop','display-desync','desync'},
    'scope': {'original','motion'},
}
CADENCE_FIELDS = ('avg_fps','reference_fps','measured_fps','windows','intervals',
                  'min_interval_ms','median_interval_ms','max_interval_ms')
VIDEO_FORMAT_VALUES = {
    'pixel_format': {'yuv420p','yuvj420p','yuv420p10','yuv420p10le','yuv422p','yuv422p10','yuv422p10le',
                     'yuv444p','yuv444p10','yuv444p10le','p010','p010le','nv12'},
    'matrix': {'bt709','bt.709','bt601','bt.601','bt2020nc','bt.2020-ncl','smpte170m','bt470bg'},
    'primaries': {'bt709','bt.709','bt2020','bt.2020','smpte170m','bt470bg','display-p3'},
    'transfer': {'bt709','bt.1886','smpte2084','pq','arib-std-b67','hlg','smpte170m','srgb'},
    'range': {'tv','pc','limited','full'},
}
REPORT_STAGES = {'input','collect','serialize','privacy','destination','write','verify','response',
                 'fallback_write','fallback_verify','reveal','export'}
REPORT_CODES = {'invalid_session','invalid_report_data','report_collect_failed','report_serialize_failed',
                'privacy_check','report_destination','report_permissions','report_disk_full','report_zip_write',
                'report_zip_invalid','report_response','report_verify_failed','report_fallback_write',
                'report_fallback_verify','report_reveal_failed','report_export_failed','report_export_exists',
                'bridge_not_installed','python_missing','bridge_response_invalid','bridge_version_mismatch',
                'report_bridge_failed'}


class ReportError(ValueError):
    def __init__(self, code, stage):
        super().__init__(code)
        self.stage = stage


def report_error_fields(data):
    data = mapping(data)
    code = enum(data.get('code'), REPORT_CODES)
    stage = enum(data.get('stage'), REPORT_STAGES)
    return {'code':code,'stage':stage} if code and stage else {}



def enum(value, allowed):
    return value if isinstance(value,str) and value in allowed else None


def version(value):
    return value if isinstance(value,str) and VERSION.fullmatch(value) else None


def number(value, low=0, high=1_000_000_000):
    return round(value,4) if type(value) in (float,int) and low<=value<=high else None


def mapping(value):
    return value if isinstance(value,dict) else {}


def numeric_fields(data, names):
    if not isinstance(data,dict):
        return {}
    return {name:n for name in names if (n:=number(data.get(name))) is not None}


def output_timeline(rows):
    if not isinstance(rows,list):
        return []
    result=[]
    for sample in rows[-120:]:
        sample=mapping(sample)
        offset=number(sample.get('at_ms'),0,180_000)
        scope=enum(sample.get('scope'),OUTPUT_MODES['scope'])
        if offset is None or scope is None:
            continue
        fields={key:value for key in OUTPUT_COUNTERS+OUTPUT_RATES
                if (value:=number(sample.get(key),0,1_000_000_000)) is not None}
        for key in ('avsync_s','av_correction_s'):
            if (value:=number(sample.get(key),-3600,3600)) is not None:
                fields[key]=value
        for key in ('cache_wait','paused','seeking','display_sync_active'):
            if type(sample.get(key)) is bool:
                fields[key]=sample[key]
        for key,allowed in OUTPUT_MODES.items():
            if (value:=enum(sample.get(key),allowed)) is not None:
                fields[key]=value
        result.append({'at_ms':offset,**fields})
    return result


def video_format_fields(data):
    data=mapping(data)
    result={**numeric_fields(data,('width','height','bit_depth')),
            **{k: v for k, opts in VIDEO_FORMAT_VALUES.items() if (v:=enum(data.get(k),opts))}}
    if 'bit_depth' not in result and (pixels:=result.get('pixel_format')):
        result['bit_depth']=10 if '10' in pixels else 8
    return result


def media_fields(data):
    data = mapping(data)
    raw_cadence = mapping(data.get('cadence'))
    cadence = numeric_fields(raw_cadence, CADENCE_FIELDS)
    if status := enum(raw_cadence.get('status'), {'constant','variable','unverified'}):
        cadence['status'] = status
    return {**numeric_fields(data,('fps',)),**video_format_fields(data),
            'cadence':cadence,
            'timeline':enum(data.get('timeline'),{'cfr','pts'}),
            'adaptive_eligible':data.get('adaptive_eligible') if type(data.get('adaptive_eligible')) is bool else None,
            'codec':enum(data.get('codec'),MEDIA_CODECS),
            'reason':enum(data.get('reason'),MEDIA_REASONS),
            'supported':data.get('supported') if type(data.get('supported')) is bool else None}


def stats(values):
    if not values:
        return {}
    values=sorted(values)
    return {'samples':len(values),'median':round(statistics.median(values),4),
            'p95':values[math.ceil(.95*len(values))-1]}


def seek_rows(data):
    if not isinstance(data,list):
        return []
    rows=[]
    for row in data[-120:]:
        if not isinstance(row,dict) or type(row.get('step')) is not int or row['step'] not in (-10,-5,0,5,10):
            continue
        duration=number(row.get('restartMs'),0,120_000)
        mode=enum(row.get('mode'),{'original','motion'})
        if duration is None or mode is None:
            continue
        hit=row.get('cacheHit')
        rows.append({'mode':mode,'step_s':row['step'],'player_cache_hit':hit if type(hit) is bool else None,
                     'restart_ms':duration,'cache_wait_count':number(row.get('waits'),0,120)})
    return rows


def seek_groups(rows):
    grouped=defaultdict(list)
    for row in rows:
        grouped[(row['mode'],row['step_s'],row['player_cache_hit'])].append(row)
    return [{'mode':mode,'step_s':step,'player_cache_hit':hit,
             'cache_wait_count':sum(row['cache_wait_count'] or 0 for row in items),
             'restart_ms':stats([row['restart_ms'] for row in items])}
            for (mode,step,hit),items in grouped.items()]


def project_engine(raw):
    d=mapping(raw)
    diag=mapping(d.get('playback_diagnostics'))
    p=mapping(diag.get('mpv_property_values'))
    player={key:{which:n for which in ('min','max','last')
                 if (n:=number(mapping(p.get(key)).get(which),-60,1_000_000_000)) is not None}
            for key in PLAYER_FIELDS if key in p}
    w=mapping(d.get('work_timing'))
    stages={}
    for field,key,allowed in (('video','duration_s',('decode_intermediate','pipe_decode','mvtools_h264','raw_fallback')),
                              ('audio_http','wait_s',('audio_http',)),
                              ('audio_encode','ffmpeg_s',('audio_encode',))):
        rows=w.get(field,[])
        if field=='audio_encode':
            rows=mapping(d.get('audio')).get('encode_timings',[])
        if not isinstance(rows,list):
            continue
        for stage in allowed:
            vals=[]
            for row in rows[-2048:]:
                row=mapping(row)
                if field=='audio_http' and 'wait_s' not in row:
                    begin,end=number(row.get('requested_s')),number(row.get('ready_s'))
                    value=number(end-begin) if begin is not None and end is not None else None
                else:
                    value=number(row.get(key))
                if value is not None and (field!='video' or row.get('stage')==stage):
                    vals.append(value)
            stages[stage]=stats(vals)
    seeks=mapping(d.get('seek_timeline_2s')).get('seek_events')
    seeks=seeks[-60:] if isinstance(seeks,list) else []
    return {
        'timing':numeric_fields(d,('initial_prepare_s','elapsed_s','output_fps')),
        'session_end':enum(d.get('bridge_stop_reason'),{'requested_by_user','safety_guard','player_disconnected',
                                                       'plugin_did_not_connect','maximum_session_time'}),
        'video':numeric_fields(d.get('video'),VIDEO_FIELDS),
        'pts_timeline':numeric_fields(d.get('pts_timeline'),PTS_COUNTS),
        'audio':numeric_fields(d.get('audio'),AUDIO_FIELDS),
        'adaptive':numeric_fields(d.get('adaptive'),('native_segments','motion_segments','motion_errors',
                                                    'delivery_errors','native_cache_bytes')),
        'buffering':numeric_fields(diag,('cache_wait_count','cache_wait_observed_seconds','samples_recorded')),
        'player':player,
        'seek_dispatch':numeric_fields(mapping(d.get('video')).get('seek_dispatch'),
                                       ('superseded','already_ready','failed')),
        'stage_seconds':stages,
        'engine_seek_seconds':[numeric_fields(row,('first_segment_ready_from_seek_s',
                                                  'first_http_response_prepared_from_seek_s',
                                                  'first_playhead_progress_from_seek_s')) for row in seeks]
    }


def active_snapshot(ready_file):
    match=READY_URL.fullmatch(str(load_json(ready_file).get('url','')))
    if not match or not 1<=int(match[1])<=65535:
        return {}
    conn=http.client.HTTPConnection('127.0.0.1',int(match[1]),timeout=2)
    try:
        conn.request('GET',f'/s/{match[2]}/motion-report')
        response=conn.getresponse()
        if response.status==200:
            return mapping(json.loads(response.read(1000000)))
    except (ValueError,OSError,http.client.HTTPException):
        pass
    finally:
        conn.close()
    return {}


def iina_version():
    for path in (Path('/Applications/IINA.app'),Path.home()/'Applications'/'IINA.app'):
        try:
            with (path/'Contents'/'Info.plist').open('rb') as f:
                info=plistlib.load(f)
            if info.get('CFBundleIdentifier')=='com.colliderli.iina':
                return version(info.get('CFBundleShortVersionString'))
        except (OSError,ValueError,plistlib.InvalidFileException):
            pass
    return None


PLAYER_TIMING_EVENTS = {'seek_retain_begin','seek_retain_confirmed','window_seen','register_begin','register_return','select_begin','select_return',
    'remove_begin','remove_return','original_select_begin','original_select_return','fps_confirmed',
    'seek_event','playback_restart','video_reconfig','audio_reconfig','cache_begin','cache_end',
    'add_begin','add_return','indexed_attaching','indexed_align','indexed_paused','indexed_seeking',
    'indexed_decoding','indexed_active','indexed_supply_wait','indexed_restoring','indexed_reapplied'}
WORKER_TIMING_EVENTS = {'prepare_begin','prepare_return','assemble_begin','assemble_return','window_published'}


def timing_events(rows, choices):
    if not isinstance(rows,list):
        return []
    output = []
    for row in rows[-48:]:
        if not isinstance(row,list) or len(row)!=2:
            continue
        event = enum(row[0],choices)
        elapsed = number(row[1],0,86_400_000)
        if event is not None and elapsed is not None:
            output.append([event,elapsed])
    if output:
        first = output[0][1]
        for event in output:
            event[1] = max(0,event[1]-first)
    return output


def report_document(client, media, engine, dependency_state, revision, protocol, failure, failure_codes, engine_display_version=None):
    client=mapping(client)
    engine=mapping(engine)
    rows=seek_rows(client.get('seeks'))
    player=mapping(client.get('player'))
    metrics=numeric_fields(player,PLAYER_FIELDS)
    if (avsync:=number(player.get('avsync_s'),-3600,3600)) is not None:
        metrics['avsync_s']=avsync
    phases=client.get('phases')
    phases=phases[-30:] if isinstance(phases,list) else []
    media=media_fields(media or client.get('media'))
    playback_reason=enum(client.get('error'),MEDIA_REASONS)
    if playback_reason and client.get('phase')=='unsupported':
        media.update(supported=False,reason=playback_reason)
    if client.get('phase')=='finished':
        failure={}
    error_stage=enum(failure.get('stage'),ERROR_STAGES)
    native=mapping(client.get('nativeTrack'))
    worker=mapping(engine.get('native_track'))
    deferrals={'paused','seeking','source_stabilizing','cache_wait'}
    modes={'fast','smooth','legacy'}
    selected=enum(client.get('selected_policy'),modes)
    applied=enum(client.get('applied_policy'),modes)
    supply=enum(client.get('video_supply'),{'indexed_matroska','original'})
    supply=supply if native.get('video_supply')=='indexed_matroska' else None
    indexed=mapping(engine.get('indexed_track'))
    resources=mapping(engine.get('resource_budget'))
    routes=('raw_10bit','cfr_raw','cfr_ffv1','cfr_10bit','pts','duplicate','window_mux','indexed_mux','indexed_read','hls_source')
    resource_counts=tuple(
        route+suffix for route in routes for suffix in ('','_deferred','_would_defer')
    )+('cfr_raw_candidate','cfr_high_raw','cfr_high_raw_denied','cfr_extra_raw','cfr_extra_raw_denied')
    performance=enum(client.get('performance_mode'),{'normal','high'})
    active_performance=enum(client.get('active_performance_mode'),{'normal','high'})
    return {
        'schema':1,'IINA':iina_version(),'plugin':version(client.get('version')),
        **({'performance_mode':performance} if performance else {}),
        **({'active_performance_mode':active_performance} if active_performance else {}),
        'bridge_revision':version(revision),'engine_display_version':version(engine_display_version),
        'bridge_protocol':version(protocol),
        'macOS':version(platform.mac_ver()[0]),'architecture':enum(platform.machine(),{'arm64','x86_64'}),
        'dependency_presence':{k:dependency_state.get(k) is True for k in
                               ('python3','ffmpeg','ffprobe','vspipe','vapoursynth','ffms2','mvtools')},
        'source_video':media,'phase':enum(client.get('phase'),PLUG_PHASES),
        'recent_phases':[p for x in phases if (p:=enum(x,PLUG_PHASES)) is not None],
        'latest_failure':{'code':enum(failure.get('code'),failure_codes),
                          'plugin_error':enum(client.get('error'),PLAYER_ERRORS),'stage':error_stage},
        'player_snapshot':{**metrics,'scope':enum(client.get('player_scope'), {'original','motion'}),
                           'video_format':video_format_fields(player.get('video_format'))},
        'output_timeline':output_timeline(client.get('output_timeline')),
        'report_export_error':report_error_fields(client.get('report_error')),
        'seek_events':rows,'seek_groups':seek_groups(rows),
        'seek_counts':numeric_fields(client.get('seekTotals'),('completed','superseded')),
        'startup':numeric_fields(client.get('startup'),('preflight_s','ffprobe_s','first_video_s',
            'first_audio_s','av_validation_s','source_analysis_start_s','worker_to_prepared_s',
            'command_to_ready_ms','command_to_load_ms','bridge_ready_to_mpv_restart_ms',
            'load_to_mpv_restart_ms','command_to_mpv_restart_ms','retarget_count')),
        'preflight_reused':mapping(client.get('startup')).get('preflight_cached') is True,
        'playback_policy':{
            'selected':selected,
            'applied':applied,
            'selected_experimental':selected=='smooth',
            'applied_experimental':applied=='smooth',
            'session':enum(native.get('mode'),{'fast','smooth'}),
            **({'video_supply':supply or ('original' if indexed else 'bounded_windows')} if native else
               {'video_supply':'hls'} if applied=='legacy' else {}),
            'deferrals':numeric_fields(native.get('deferrals'),sorted(deferrals)),
            'latest_deferral':enum(native.get('last_deferral'),deferrals),
            **numeric_fields(native,('admissions',)),
        },
        'original_first':{
            **numeric_fields(native,('switches','switch_failures','fallbacks','seeks','seek_restarts',
                'outside_window_seeks','seek_repairs','confirmed_seek_repairs','ambiguous_seeks',
                'observed_inside_window_seeks','original_seeks','coalesced_seeks',
                'retained_seeks','retained_seek_fallbacks',
                'original_s','motion_s','first_ready_ms',
                'last_confirmation_ms','last_seek_restart_ms')),
            'last_position_delta_ms':number(native.get('last_position_delta_ms'),-10_000,10_000),
            'last_fallback':enum(native.get('last_fallback'),NATIVE_FALLBACKS),
            'fallback_reasons':numeric_fields(native.get('fallback_reasons'),sorted(NATIVE_FALLBACKS)),
            'selected_path':enum(native.get('selected_path'), {'original','motion_video_track','transition'}),
            'worker':numeric_fields(worker,('retargets','abandoned_segments','superseded_results',
                'motion_segments','windows_ready','failures','extended_windows','reused_segments',
                'retained_safe_windows','safe_prefix_windows',
                'peak_window_bytes','longest_window_ms')),
            'timing_scope':'mpv events and estimates' if native else None,
            'recent_events_ms':{
                'player':timing_events(native.get('events'),PLAYER_TIMING_EVENTS),
                'worker':timing_events(engine.get('native_events'),WORKER_TIMING_EVENTS),
            },
        },
        **({'indexed_video':{
            'state':enum(indexed.get('state'),{'finished','stopped'}) or 'running',
            'counters':numeric_fields(indexed.get('count'),(
                'range','open','generation','prepare','ready','reuse','delivered','connection_ended',
                'request_cancelled','busy_connections','retained_after_cancel','prefetch_superseded',
                'prefetch_reuse','encode_cancelled',
                'suppressed','unavailable_reads','timeline_unsafe_gap','timeline_invalid_pts',
                'timeline_missing_coverage','render_error','storage_low','slot_capacity','codec_change',
                'contact_timeout','peak_cache_bytes')),
        }} if indexed else {}),
        **({'resource_budget':{
            'mode':enum(resources.get('mode'),{'observe','enforced'}),
            'performance_mode':enum(resources.get('performance_mode'),{'normal','high'}),
            **{key:value for key in ('estimated_active_bytes','estimated_peak_bytes','estimated_limit_bytes',
                'raw_payload_peak_bytes','indexed_cache_bytes','indexed_cache_peak_bytes','runway_ms',
                'ffv1_intermediate_bytes','raw_limit_bytes') if (value:=number(resources.get(key),0,2**53-1)) is not None},
            'counts':numeric_fields(resources.get('counts'),resource_counts),
        }} if resources else {}),
        'engine':project_engine(engine),
    }


def write_zip(folder, document):
    try:
        report = json.dumps(document,ensure_ascii=False,indent=2,allow_nan=False).encode()
    except (ValueError, TypeError) as error:
        raise ReportError('report_serialize_failed','serialize') from error
    if SENSITIVE.search(report.decode()):
        raise ReportError('privacy_check','privacy')
    if not folder.is_absolute() or not folder.is_dir() or folder.is_symlink():
        raise ReportError('report_destination','destination')
    name = datetime.now().strftime('IINA-Motion-Diagnostics-%Y%m%d-%H%M%S-%f.zip')
    destination = folder / name
    staging = None
    stage = 'write'
    try:
        with tempfile.NamedTemporaryFile(dir=folder, prefix='.motion-report-', delete=False) as file:
            staging = Path(file.name)
            with ZipFile(file,'w',ZIP_DEFLATED) as archive:
                archive.writestr('diagnostics.json',report)
                archive.writestr('README.txt',
                    '이 ZIP은 직접 공유할 수 있습니다. restart_ms는 mpv 이벤트 기준입니다.\n'
                    'step_s가 0이면 지정한 짧은 간격 외의 탐색입니다. null은 확인 불가를 뜻합니다.\n'
                    'output_timeline은 최근 상대 시간 표본입니다. 빠진 속성은 이 재생에서 값을 얻지 못한 항목입니다.\n'
                    'avsync_s의 양수는 플레이어 내부에서 오디오가 영상을 앞선다는 뜻입니다.\n')
        stage = 'verify'
        with ZipFile(staging) as archive:
            if (staging.stat().st_size <= 0 or archive.testzip() is not None
                    or archive.read('diagnostics.json') != report):
                raise ReportError('report_zip_invalid','verify')
        stage = 'write'
        os.link(staging, destination)  # Publish a complete archive without overwriting a report.
        return destination
    except (BadZipFile, KeyError, RuntimeError) as error:
        raise ReportError('report_zip_invalid','verify') from error
    except OSError as error:
        if error.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
            code = 'report_permissions'
        elif error.errno in (errno.ENOSPC, errno.EDQUOT):
            code = 'report_disk_full'
        else:
            code = 'report_verify_failed' if stage == 'verify' else 'report_zip_write'
        raise ReportError(code,stage) from error
    finally:
        if staging is not None:
            try:
                staging.unlink(missing_ok=True)
            except OSError:
                pass
