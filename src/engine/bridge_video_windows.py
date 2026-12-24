"""Prepare bounded, video-only local files for the original-first preview.

A reader can only see complete Matroska files. Generation never runs on an
IINA media request or generates substitute frames. All timestamps are global
source positions, as in the original motion MPEG-TS segments.
"""
from collections import Counter, deque
import json
import math
import os
from pathlib import Path
import shutil
import time

from frame_timeline import TimelineError
from contextlib import nullcontext
from experiment2d_r3 import PerformanceLimit, SegmentRequestCancelled
from motion_admin import remove_session_cursor
from resource_budget import ResourceBusy

WINDOW_SEGMENTS = 8
MIN_SEGMENTS = 3
TAIL_SECONDS = 1.0
MAX_CLIP_BYTES = 96 * 1024 * 1024
MAX_STABLE_CLIP_SECONDS = 48
DEFERRALS = {'paused', 'seeking', 'source_stabilizing', 'cache_wait'}


def write_json(path, data):
    temp = path.with_suffix('.worker')
    temp.write_text(json.dumps(data, allow_nan=False))
    os.replace(temp, path)


def read_cursor(path, duration):
    try:
        if time.time()-path.stat().st_mtime > 12:
            return None
        data = json.loads(path.read_text())
        if type(data['epoch']) is not int or data['epoch'] < 0:
            return None
        if not isinstance(data['position'], (int, float)) or not 0 <= data['position'] < duration:
            return None
        data.setdefault('seeking', False)
        if data.get('defer') is not None and data['defer'] not in DEFERRALS:
            return None
        if type(data['paused']) is not bool or type(data['seeking']) is not bool or not 0.01 <= data['speed'] <= 4:
            return None
        if not math.isfinite(data['until']) or not 0 <= data['until'] <= duration + .001:
            return None
        return data
    except (OSError, TypeError, KeyError, ValueError):
        return None


def assemble(engine, folder, serial, segments, start, until):
    published = folder / f'window-{serial}.mkv'
    joined = folder / 'window-input.ts'
    temp = folder / 'window-output.mkv'
    if sum(path.stat().st_size for path in segments) > MAX_CLIP_BYTES:
        raise RuntimeError('window_resource_limit')
    try:
        with joined.open('wb') as out:
            for path in segments:
                with path.open('rb') as source:
                    shutil.copyfileobj(source, out)
        engine.run([engine.ffmpeg,'-v','error','-nostdin','-y','-copyts','-i',str(joined),
                    '-map','0:v:0','-c','copy','-avoid_negative_ts','disabled',
                    '-f','matroska',str(temp)], folder/'window-mux.log', timeout=8)
        if not 512 <= temp.stat().st_size <= MAX_CLIP_BYTES:
            raise RuntimeError('window_resource_limit')
        probe = folder/'window-probe.log'
        probe.unlink(missing_ok=True)
        engine.run([engine.ffprobe,'-v','error','-show_entries',
                    'format=start_time,duration:stream=codec_type,avg_frame_rate',
                    '-of','json',str(temp)],probe,timeout=6)
        data = json.loads(probe.read_text())
        streams = data['streams']
        if (len(streams)!=1 or streams[0]['codec_type']!='video' or
                streams[0]['avg_frame_rate']!='60/1' or
                abs(float(data['format']['start_time'])-start)>.002 or
                abs(float(data['format']['duration'])-until)>.030):
            raise RuntimeError('window_clock_mismatch')
        os.replace(temp, published)
        return published
    finally:
        joined.unlink(missing_ok=True)
        temp.unlink(missing_ok=True)


def window_capacity(step, speed, stable_seconds, render_seconds, fragment_bytes):
    if stable_seconds < 12 or not fragment_bytes or speed * render_seconds > step * .70:
        return WINDOW_SEGMENTS
    # Reserve space for container overhead and fluctuations between nearby scenes.
    by_bytes = int(MAX_CLIP_BYTES * .90 // fragment_bytes)
    return max(WINDOW_SEGMENTS, min(int(MAX_STABLE_CLIP_SECONDS // step), by_bytes))


def contiguous_parts(parts, first, end):
    files = []
    size = 0
    for index in range(first, end):
        path = parts.get(index)
        if path is None:
            break
        addition = path.stat().st_size
        if size + addition > int(MAX_CLIP_BYTES * .96):
            return files, True
        files.append(path)
        size += addition
    return files, False


def serve_windows(engine, ready_path, stop_path, cursor_path, max_wall, duration, *, smooth=False):
    folder = ready_path.parent
    status_path = folder / 'window-status.json'
    counts = Counter()
    began = last_contact = time.monotonic()
    clock_ms = time.time_ns()//1_000_000
    events = deque(maxlen=48)
    entry = None
    serial = 0
    epoch = None
    parts = {}
    fixed = getattr(engine, "fixed_plan", False)
    plus_fixed = fixed and getattr(engine,"use_plus",False)
    anchor = None
    consume_rate = 1.4 if fixed else .40
    fragment_bytes = 0
    stable_position = previous_position = previous_speed = None
    last_failure = None
    write_json(ready_path, {'ready':True,'presentation':'native_track','pid':os.getpid(),
                            'version':'2W.4','duration_s':duration})
    def record(kind):
        events.append([kind,round((time.monotonic()-began)*1000)])
    resources = getattr(engine, 'resources', None)
    def publish(state, error=None):
        write_json(status_path, {'state':state,'window':entry,'error':error,'counts':dict(counts),
                                 'timing_clock_ms':clock_ms,'events':list(events),
                                 'resource_budget':resources.snapshot() if resources else {}})
    def held(cursor):
        return cursor['seeking'] or smooth and (cursor['paused'] or cursor.get('defer'))
    publish('preparing')
    final_error = None
    try:
        while not (stop_path.is_file() or engine.stop.is_set()):
            now = time.monotonic()
            if now-began > max_wall:
                break
            cursor = read_cursor(cursor_path, duration)
            if cursor is None:
                if now-last_contact > 15:
                    break
                time.sleep(.10)
                continue
            last_contact = now
            if cursor['epoch'] != epoch:
                if epoch is not None:
                    counts['retargets'] += 1
                    counts['abandoned_segments'] += len(parts)
                epoch = cursor['epoch']
                anchor = None
                parts.clear()
                stable_position = previous_position = previous_speed = None
                entry = None
                last_failure = None
                final_error = None
                publish('preparing')
            # A paused first cursor has no consumption horizon. Do not lock
            # QHD to its stationary position while playback is about to start.
            # Finish an already running fragment, but schedule no new one.
            if plus_fixed and cursor['paused']:
                counts['paused_waits'] += 1
                stable_position = previous_position = previous_speed = None
                time.sleep(.10)
                continue
            if held(cursor):
                stable_position = previous_position = previous_speed = None
                time.sleep(.10)
                continue
            step = engine.video_seg_seconds
            position = cursor['position']
            speed = cursor['speed']
            remaining = cursor['until'] - position
            if resources:
                resources.record_runway(remaining)
            if (remaining <= 0 or cursor['paused'] or speed != previous_speed or
                    previous_position is not None and position < previous_position - .25):
                stable_position = None
            elif stable_position is None:
                stable_position = position
            previous_position, previous_speed = position, speed
            stable_seconds = 0 if stable_position is None else position - stable_position
            capacity = window_capacity(step, speed, stable_seconds, consume_rate, fragment_bytes)
            waiting = bool(entry and position < entry['until_s']-TAIL_SECONDS and
                           cursor['until'] < entry['until_s']-.01)
            # Prepare at most one fragment during player acknowledgement.
            # Never publish a successor until the current track is owned.
            # A new QHD window can arrive before its start time. Use
            # that lead to prefetch a single fragment. If the player can
            # already switch, reserve this short interval for the decoder.
            early = not (plus_fixed and step == 3) or (waiting and position < entry['from_s'] - .35)
            pending = (waiting and plus_fixed and early and not cursor['paused'] and
                       position >= entry['from_s'] - step and
                       entry['until_s'] + step <= duration)
            if (entry and position < entry['until_s']-TAIL_SECONDS and
                    (cursor['paused'] or (waiting and not pending))):
                time.sleep(.10)
                continue
            # Start the next bounded clip early enough to finish it before its
            # predecessor expires. Do not render unrelated stretches of media.
            if not fixed and remaining > max(4.5, capacity*consume_rate*speed+2):
                time.sleep(.10)
                continue
            estimate = 0 if cursor['paused'] else min(6, MIN_SEGMENTS*consume_rate*speed)
            target = position + estimate
            if cursor['until'] > position:
                target = max(target, cursor['until']-4)
            first = min(engine.count-1, int(target // step))
            if fixed:
                # Keep the same 12-second horizon and byte ceiling. The first
                # 3-second piece in each successor is shared with its predecessor.
                capacity = MIN_SEGMENTS if cursor['paused'] else (4 if plus_fixed and step == 3 else 6)
                overlap = entry and position < entry['until_s'] - .8
                if anchor is None or position >= (anchor + capacity) * step - .8:
                    if overlap:
                        anchor = max(0, round(entry['until_s'] / step) - 1)
                    else:
                        # Give a 4 x 3s QHD window its full real-time preparation
                        # horizon. Enter near its first timestamp, without moving the
                        # playhead. Leave a shorter final window at the tail.
                        horizon = 12 if plus_fixed and step == 3 else 10
                        lead = 0 if cursor['paused'] else max(horizon, capacity * consume_rate + 1) * speed
                        anchor = min(max(0, engine.count - capacity), int((position + lead) // step))
                first = anchor
            end = min(engine.count, first+capacity)
            if last_failure == (epoch, first):
                time.sleep(.10)
                continue
            if end-first < MIN_SEGMENTS:
                time.sleep(.15)
                continue
            parts = {index:path for index,path in parts.items()
                     if first <= index < end and path.is_file()}
            index = next((i for i in range(first,end) if i not in parts), None)
            if pending and (index is None or index != round(entry['until_s'] / step)):
                time.sleep(.05)
                continue
            def superseded():
                current = read_cursor(cursor_path, duration)
                return (stop_path.is_file() or current is None or
                        current['epoch'] != epoch or held(current))
            request = engine.segment_request if resources and resources.enforced else lambda _: nullcontext()
            try:
                if index is not None:
                    started = time.monotonic()
                    hits_before = getattr(engine, 'cache_hits', 0)
                    record('prepare_begin')
                    with request(superseded):
                        fragment = engine.process_segment(index,'native_window')
                    record('prepare_return')
                    current = read_cursor(cursor_path, duration)
                    if current is None or current['epoch'] != epoch or held(current) or stop_path.is_file():
                        counts['superseded_results'] += 1
                        continue
                    if plus_fixed:
                        # Decode can take almost a whole segment. Re-read the active
                        # track's runway instead of deciding with stale lead time.
                        remaining = current['until'] - current['position']
                        speed = current['speed']
                    if getattr(engine, 'cache_hits', 0) > hits_before:
                        counts['reused_segments'] += 1
                    else:
                        consume_rate = .72*consume_rate + .28*min(8,time.monotonic()-started)
                        size = fragment.stat().st_size
                        fragment_bytes = .75*fragment_bytes + .25*size if fragment_bytes else size
                    parts[index] = fragment
                    counts['motion_segments'] += 1
                if pending:
                    continue
                files, byte_limited = contiguous_parts(parts, first, end)
                count = len(files)
                deadline = entry and remaining <= (max(3.0, consume_rate * speed + 1.8) if plus_fixed else max(1.5, consume_rate * speed + .5))
                if fixed and count < end-first and not byte_limited and not deadline:
                    continue
                if count < MIN_SEGMENTS or (count < end-first and
                        not byte_limited and position + max(2, consume_rate*speed*2) < first*step):
                    if byte_limited and count < MIN_SEGMENTS:
                        raise RuntimeError('window_resource_limit')
                    continue
                # Keep the active track selected while there is still time to
                # prepare a larger replacement. At the deadline, release a safe
                # shorter clip instead of awaiting the full adaptive horizon.
                if (capacity > WINDOW_SEGMENTS and count < end-first and not byte_limited and
                        remaining > max(3.5, (2.6 + 2*consume_rate)*speed)):
                    continue
                until = min(duration,(first+count)*step)
                if entry and until < entry['until_s'] + (step if fixed else 3*step):
                    if not (fixed and until == duration and until > entry['until_s']):
                        time.sleep(.10)
                        continue
                serial += 1
                record('assemble_begin')
                with request(superseded), (engine.video_claim('window_mux') if resources else nullcontext()):
                    published = assemble(engine,folder,serial,files,first*step,until)
                record('assemble_return')
                current = read_cursor(cursor_path,duration)
                if current is None or current['epoch'] != epoch or held(current) or stop_path.is_file():
                    counts['superseded_results'] += 1
                    published.unlink(missing_ok=True)
                    continue
                entry = {'serial':serial,'epoch':epoch,'from_s':first*step,'until_s':until}
                anchor = None
                counts['windows_ready'] += 1
                counts['extended_windows'] += count > WINDOW_SEGMENTS
                counts['peak_window_bytes'] = max(counts['peak_window_bytes'], published.stat().st_size)
                counts['longest_window_ms'] = max(counts['longest_window_ms'], round((until-first*step)*1000))
                record('window_published')
                publish('ready')
                # mpv holds its own open descriptors. Keep two previous names for
                # the bounded interval between plugin read, track-add and ack.
                for old in folder.glob('window-*.mkv'):
                    if int(old.stem.rsplit('-',1)[1]) < serial-2:
                        old.unlink(missing_ok=True)
            except SegmentRequestCancelled:
                counts['cancelled_work'] += 1
                continue
            except ResourceBusy:
                counts['resource_deferrals'] += 1
                time.sleep(.10)
                continue
            except (TimelineError, RuntimeError, OSError, KeyError, ValueError) as error:
                if stop_path.is_file() or engine.stop.is_set():
                    break
                last_failure = epoch, first
                counts['failures'] += 1
                code = str(error) if isinstance(error, (TimelineError, PerformanceLimit)) or str(error) in (
                    'window_resource_limit','window_clock_mismatch') else 'window_generation_failed'
                final_error = code
                # A future fragment can fail cadence verification while the
                # active or already rendered prefix is still safe.
                if fixed and isinstance(error, TimelineError) and entry and index is not None:
                    safe_files, _ = contiguous_parts(parts, first, index)
                    safe_until = min(duration, (first + len(safe_files)) * step)
                    if len(safe_files) >= MIN_SEGMENTS and safe_until > entry['until_s']:
                        serial += 1
                        try:
                            with request(superseded), engine.video_claim('window_mux'):
                                assembled = assemble(engine, folder, serial, safe_files, first*step, safe_until)
                            if superseded():
                                assembled.unlink(missing_ok=True)
                                continue
                            entry = {'serial':serial, 'epoch':epoch, 'from_s':first*step, 'until_s':safe_until}
                            counts['windows_ready'] += 1
                            counts['safe_prefix_windows'] += 1
                        except (SegmentRequestCancelled, RuntimeError, OSError, ValueError):
                            pass
                    counts['retained_safe_windows'] += 1
                    publish('ready', code)
                else:
                    publish('unavailable', code)
                # A hard failure should not create a retry loop during playback.
                while not (stop_path.is_file() or engine.stop.is_set()):
                    current = read_cursor(cursor_path,duration)
                    if current is None or current['epoch'] != epoch:
                        break
                    time.sleep(.15)
    finally:
        remove_session_cursor(ready_path, cursor_path)
        for path in folder.glob('window-*.mkv'):
            path.unlink(missing_ok=True)
        entry = None
        publish('stopped',final_error)
