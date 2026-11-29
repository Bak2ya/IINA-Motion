"""Map decoded display frames to the original media clock's 60 Hz grid."""

from bisect import bisect_right
from collections import Counter
from fractions import Fraction
from pathlib import Path
import re


OUTPUT_RATE = 60
FLOW_STEPS = 32
RAW_LIMIT = 480 * 1024 * 1024
TIMELINE_REASONS = {'timeline_analysis_required', 'timeline_invalid_pts', 'timeline_missing_coverage',
                    'timeline_unsafe_gap', 'timeline_resource_limit'}
PTS_COUNTS = ('segments', 'original_frames', 'motion_candidates', 'held_frames', 'edge_frames')
_CLOCK = re.compile(r'\[Parsed_showinfo_\d+ @ [^\]]+\] config in time_base: (\d+/\d+)')
_FRAME = re.compile(r'\[Parsed_showinfo_\d+ @ [^\]]+\]\s+n:\s*(\d+)\s+pts:\s*(\S+)')
_PACKET = re.compile(r'demuxer\+ffmpeg -> [^\n]*?type:video pkt_pts:(\S+)')


class TimelineError(RuntimeError):
    pass


def decoded_clock(path, frame_count=None, require_packets=False, min_frames=2):
    """Read display-order timings emitted by the decoder that supplied the pixels."""
    with Path(path).open(encoding='utf-8', errors='replace') as log:
        data = log.read(2 * 1024 * 1024 + 1)
    if len(data) > 2 * 1024 * 1024:
        raise TimelineError('timeline_resource_limit')
    clocks = _CLOCK.findall(data)
    frames = _FRAME.findall(data)
    try:
        if len(clocks) != 1 or (frame_count is not None and len(frames) != frame_count):
            raise ValueError
        tick = Fraction(clocks[0])
        if not 0 < tick <= 1:
            raise ValueError
        pts = [int(timestamp) for _, timestamp in frames]
        if (len(pts) < min_frames or [int(n) for n, _ in frames] != list(range(len(pts)))
                or any(b <= a for a, b in zip(pts, pts[1:]))):
            raise ValueError
        if require_packets:
            # ffmpeg filters receive the decoder's best-effort PTS. Check the
            # packet audit before trusting a display clock that may be repaired.
            packet_pts = Counter(int(value) for value in _PACKET.findall(data))
            if any(packet_pts[p] != 1 for p in pts):
                raise ValueError
    except (ValueError, ZeroDivisionError):
        raise TimelineError('timeline_invalid_pts') from None
    return pts, tick


def output_plan(pts, tick, first, count, final=False):
    """Select an original frame or a bounded motion phase for each output PTS."""
    if count < 1 or first < 0:
        raise TimelineError('timeline_invalid_pts')
    scale = tick.numerator * OUTPUT_RATE
    positions = [p * scale for p in pts]
    unit = tick.denominator
    tolerance = max(unit // 60, min(scale // 2, unit // 30))
    result = []
    stats = Counter()
    for index in range(first, first + count):
        target = index * unit
        left = bisect_right(positions, target) - 1
        if left < 0:
            if first != 0 or positions[0] - target > 3 * unit:
                raise TimelineError('timeline_missing_coverage')
            result.append((0, 0))
            stats['edge_frames'] += 1
            continue
        distance = target - positions[left]
        if distance <= tolerance:
            result.append((left, 0))
            stats['original_frames'] += 1
            continue
        if left + 1 == len(positions):
            if not final or distance > 6 * unit:
                raise TimelineError('timeline_missing_coverage')
            result.append((left, 0))
            stats['edge_frames'] += 1
            continue
        right = positions[left + 1] - target
        interval = distance + right
        if right <= tolerance or interval * 5 <= 6 * unit:
            result.append((left + (right < distance), 0))
            stats['original_frames'] += 1
        elif interval > 15 * unit:
            raise TimelineError('timeline_unsafe_gap')
        elif interval > 6 * unit:
            result.append((left, 0))
            stats['held_frames'] += 1
        else:
            phase = (2 * FLOW_STEPS * distance + interval) // (2 * interval)
            result.append((left + (phase == FLOW_STEPS), 0 if phase == FLOW_STEPS else phase))
            stats['motion_candidates' if 0 < phase < FLOW_STEPS else 'original_frames'] += 1
    return result, dict(stats)


def constant_spacing(pts, tick, rate):
    """Detect local changes before the CFR decoder's normalization step."""
    tolerance = min(max(tick * Fraction(11, 10), Fraction(35, 100_000)), Fraction(1, 5) / rate)
    first = pts[0]
    return all(abs((now - first) * tick - n / rate) <= tolerance
               for n, now in enumerate(pts))


# RAW_INPUT_SCRIPT supplies a one-to-one display-order pixel clip named source.
# A dense virtual index grid addresses pair phases. Only selected frames are
# requested from MVTools, and none of the virtual times become media PTS.
RENDER_SCRIPT = """
pts, tick = decoded_clock(DECODE_LOG, source.num_frames, require_packets=True)
plan, stats = output_plan(pts, tick, FIRST, COUNT, FINAL)
flow = None
if any(phase for _, phase in plan):
    sup = core.mv.Super(source, pel=1, sharp=1)
    bw = core.mv.Analyse(sup, isb=True, blksize=32, overlap=8, search=3, searchparam=1, pelsearch=1)
    fw = core.mv.Analyse(sup, isb=False, blksize=32, overlap=8, search=3, searchparam=1, pelsearch=1)
    flow = core.mv.FlowFPS(source, sup, bw, fw, num=60*FLOW_STEPS, den=1, blend=False)
    flow = core.std.AssumeFPS(flow, fpsnum=60, fpsden=1)
output_frames = [flow[i*FLOW_STEPS+phase] if phase else source[i] for i, phase in plan]
print('MOTION_PTS_PLAN', json.dumps(stats), file=sys.stderr, flush=True)
core.std.Splice(output_frames).set_output()
"""
