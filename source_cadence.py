"""Bounded video packet PTS sampling for the constant-rate MVTools path."""

from fractions import Fraction
from hashlib import sha256
import json
import os
from pathlib import Path
import statistics
import subprocess
import tempfile


SAMPLE_PACKETS = 112
STANDARD_RATES = (Fraction(24000, 1001), Fraction(24), Fraction(25),
                  Fraction(30000, 1001), Fraction(30), Fraction(36),
                  Fraction(40), Fraction(42), Fraction(48), Fraction(50),
                  Fraction(60000, 1001), Fraction(60))


def parse_rate(value):
    try:
        rate = Fraction(value)
        return rate if 0 < rate < 480 else None
    except (ValueError, ZeroDivisionError, TypeError):
        return None


def measure(windows, time_base, avg_rate, reference_rate):
    """Use display order, retaining integer ticks until computing the report."""
    ordered = [sorted(window) for window in windows]
    gaps = [b - a for window in ordered for a, b in zip(window, window[1:])]
    data = {'avg_fps': float(avg_rate) if avg_rate else None,
            'reference_fps': float(reference_rate) if reference_rate else None,
            'windows': len(ordered), 'intervals': len(gaps), 'status': 'unverified'}
    if not gaps:
        return None, data
    data.update(min_interval_ms=float(min(gaps) * time_base * 1000),
                median_interval_ms=float(statistics.median(gaps) * time_base * 1000),
                max_interval_ms=float(max(gaps) * time_base * 1000))
    if len(gaps) < 16 or not all(len(window) >= 8 for window in ordered):
        return None, data
    # Containers such as MKV round frame timestamps to a millisecond. Allow
    # one tick of quantization and check accumulated drift across each sample.
    tolerance = max(float(time_base) * 1.1, 0.00035)
    spans = [window[-1] - window[0] for window in ordered]
    elapsed = sum(spans) * time_base
    observed = (Fraction(len(gaps)) / elapsed).limit_denominator(1001) if elapsed > 0 else None
    for rate in dict.fromkeys((avg_rate, reference_rate, *STANDARD_RATES, observed)):
        if rate is None:
            continue
        period = 1 / float(rate)
        if all(gap > 0 and abs(float(gap * time_base) - period) <= tolerance for gap in gaps) and all(
            abs(float((pts - window[0]) * time_base) - n * period) <= tolerance
            for window in ordered for n, pts in enumerate(window)
        ):
            data.update(status='constant', measured_fps=float(rate))
            return rate, data
    # Even an unfamiliar fractional CFR rate can be distinguished from a
    # varying cadence. Without a reliable rational rate, retain original video.
    window_rates = [(len(window) - 1) / float((window[-1] - window[0]) * time_base)
                for window in ordered if window[-1] > window[0]]
    data['measured_fps'] = statistics.median(window_rates) if window_rates else None
    period = 1 / data['measured_fps'] if data['measured_fps'] else 0
    if any(gap <= 0 or abs(float(gap * time_base) - period) > tolerance * 1.25 for gap in gaps):
        data['status'] = 'variable'
    return None, data


def probe_cadence(ffprobe, source, duration, meta, avg_rate):
    reference = parse_rate(meta.get('r_frame_rate'))
    time_base = parse_rate(meta.get('time_base'))
    if not time_base or not 0 < duration <= 12 * 3600:
        return None, measure([], Fraction(1), avg_rate, reference)[1]
    starts = (0, duration * .31, duration * .68) if duration >= 20 else (0,)
    intervals = ','.join(f'{start:.3f}%+#{SAMPLE_PACKETS}' for start in starts)
    try:
        proc = subprocess.run([ffprobe, '-v', 'error', '-select_streams', str(meta['index']),
                               '-read_intervals', intervals, '-show_packets',
                               '-show_entries', 'packet=pts', '-of', 'json', str(source)],
                              capture_output=True, text=True, timeout=3.5, check=True)
        packets = json.loads(proc.stdout)['packets']
        groups = [packets[i:i + SAMPLE_PACKETS] for i in range(0, len(packets), SAMPLE_PACKETS)]
        if len(groups) != len(starts) or any(len(g) != SAMPLE_PACKETS for g in groups[:-1]):
            raise ValueError('sample windows incomplete')
        # Seeking and packet-count cuts can leave B-frames outside the edges
        # of the sample. Trim those edges on long windows before measuring.
        windows = [sorted(int(packet['pts']) for packet in group) for group in groups]
        windows = [window[6:-6] if len(window) > 36 else window for window in windows]
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError):
        windows = []
    return measure(windows, time_base, avg_rate, reference)


def probe_video_tail(ffprobe, source, duration, stream_index):
    """Find the final video PTS on the file clock without trusting audio duration."""
    packet_limit = 1024
    interval = f'{max(0, duration - 8):.3f}%+#{packet_limit}'
    try:
        trial = subprocess.run([ffprobe, '-v', 'error', '-select_streams', str(stream_index),
                                '-read_intervals', interval, '-show_packets',
                                '-show_entries', 'packet=pts_time:format=start_time', '-of', 'json', str(source)],
                               capture_output=True, text=True, timeout=3.5, check=True)
        result = json.loads(trial.stdout)
        packets = result['packets']
        if trial.stderr or not 0 < len(packets) < packet_limit:
            raise ValueError('final video packet not verified')
        start = Fraction(result['format']['start_time'])
        tail = max(Fraction(packet['pts_time']) for packet in packets) - start
        if not 0 < tail <= duration:
            raise ValueError('final video timestamp outside source')
        return float(tail)
    except (OSError, subprocess.SubprocessError, KeyError, ValueError, TypeError, ZeroDivisionError) as error:
        raise RuntimeError('bridge_unsupported_duration') from error


def verified_cadence(ffprobe, source, duration, meta, avg_rate, cache_file=None):
    """Reuse the last decision only while the source identity is unchanged."""
    if cache_file is None:
        return probe_cadence(ffprobe, source, duration, meta, avg_rate)

    def fingerprint():
        ref = source.stat()
        identity = (str(source), ref.st_dev, ref.st_ino, ref.st_size,
                    ref.st_mtime_ns, ref.st_ctime_ns, duration, str(avg_rate),
                    meta.get('r_frame_rate'), meta.get('time_base'), meta.get('index'))
        return sha256(repr(identity).encode()).hexdigest()

    signature = None
    try:
        signature = fingerprint()
        with cache_file.open('rb') as file:
            cached = json.loads(file.read(4096))
        if cached.get('fingerprint') == signature:
            data = cached['cadence']
            rate = parse_rate(cached['rate'])
            if (isinstance(data, dict) and data.get('status') in ('constant','variable')
                    and (rate is not None) == (data['status'] == 'constant')):
                return rate, data
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass

    rate, data = probe_cadence(ffprobe, source, duration, meta, avg_rate)
    if signature and data['status'] in ('constant','variable'):
        staging = None
        try:
            if signature == fingerprint():
                with tempfile.NamedTemporaryFile(dir=cache_file.parent, mode='w',
                                                 prefix='.cadence-', delete=False) as file:
                    staging = Path(file.name)
                    json.dump({'fingerprint':signature,'rate':str(rate) if rate else None,
                               'cadence':data},file)
                os.replace(staging, cache_file)
        except OSError:
            pass
        finally:
            if staging is not None:
                try:
                    staging.unlink(missing_ok=True)
                except OSError:
                    pass
    return rate, data
