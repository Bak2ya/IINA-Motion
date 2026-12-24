"""Per-engine video working-set estimates and concurrent admission."""
from collections import Counter
from contextlib import contextmanager
from fractions import Fraction
from math import ceil
import os
import subprocess
from threading import Lock

MIB = 1024**2
GIB = 1024**3
LEGACY_RAW_LIMIT = 384 * MIB
# The 400 MiB range was already active on the validated memory tier. Jobs
# beyond it require a fresh pressure check in either performance mode.
PREVIOUS_CFR_LIMIT = 400 * MIB
VALIDATED_CFR_LIMIT = 512 * MIB
VALIDATED_FHD10_LIMIT = 768 * MIB
WORKING_BYTES = {
    'cfr_raw': 1792 * MIB,
    'cfr_ffv1': 2048 * MIB,
    'cfr_10bit': 2560 * MIB,
    'raw_10bit': 2560 * MIB,
    'pts': 2560 * MIB,
    'duplicate': 512 * MIB,
    'hls_source': 768 * MIB,
    'window_mux': 128 * MIB,
    'indexed_mux': 192 * MIB,
    'indexed_read': 64 * 1024,
}


def yuv420_frame_bytes(width, height):
    if min(width, height) < 2 or width % 2 or height % 2:
        raise ValueError('invalid planar 4:2:0 dimensions')
    return width * height + 2 * (width // 2) * (height // 2)


def cfr_payload_bound(width, height, rate, seconds):
    return yuv420_frame_bytes(width, height + 2) * (ceil(Fraction(str(seconds)) * rate) + 2)


class ResourceBusy(RuntimeError):
    def __init__(self):
        super().__init__('video_resource_busy')


def mac_memory_pressure_normal():
    # The userspace XNU sysctl reports NOTE_MEMORYSTATUS_PRESSURE_NORMAL as 1.
    try:
        result = subprocess.run(
            ['/usr/sbin/sysctl', '-n', 'kern.memorystatus_vm_pressure_level'],
            capture_output=True, timeout=.25, check=True)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.stdout.strip() == b'1'


class ResourceBudget:
    def __init__(self, memory, policy, performance='normal'):
        self.lock = Lock()
        self.enforced = policy == 'auto' and memory >= 48 * GIB
        self.limit = min(6 * GIB, memory // 8) if memory >= 32 * GIB else 4 * GIB
        self.performance = performance
        self.raw_limit = LEGACY_RAW_LIMIT
        if self.enforced:
            self.raw_limit = VALIDATED_CFR_LIMIT
        self.used = self.peak = self.slots = self.raw = self.payload = 0
        self.cache = self.cache_peak = self.ffv1_bytes = 0
        self.counts = Counter()
        self.runway_ms = None

    @classmethod
    def for_host(cls, policy, performance='normal'):
        try:
            memory = os.sysconf('SC_PHYS_PAGES') * os.sysconf('SC_PAGE_SIZE')
        except (OSError, ValueError):
            memory = 0
        return cls(memory, policy, performance)

    def worker_nice(self):
        # Keep both workers behind interactive applications. High keeps
        # more compute access under competition on the validated host tier.
        return 5 if self.performance == 'high' and self.extended_formats_allowed() else 10

    def extended_formats_allowed(self):
        return self.enforced and mac_memory_pressure_normal()

    @contextmanager
    def claim(self, route, payload=0, *, plus=False):
        raw = route in ('raw_10bit', 'cfr_raw')
        cpu = route in ('raw_10bit','cfr_raw','cfr_ffv1','cfr_10bit','pts','duplicate','hls_source')
        estimated = WORKING_BYTES[route] + payload
        if plus:
            if route != 'cfr_raw' or payload > self.raw_limit or not self.extended_formats_allowed():
                raise ResourceBusy()
            # Account for the Plus vector fields, working frames and encoder.
            # Keep the raw payload ceiling and the total admission limit intact.
            estimated = 4096 * MIB + payload
        extended_raw = raw and payload > PREVIOUS_CFR_LIMIT
        if ((extended_raw and (payload > self.raw_limit or not self.extended_formats_allowed()))
                or (route in ('cfr_10bit','raw_10bit') and not self.extended_formats_allowed())):
            with self.lock:
                self.counts['cfr_extra_raw_denied' if raw else 'cfr_10bit_deferred'] += 1
            raise ResourceBusy()
        with self.lock:
            denied = (self.used + self.cache + estimated > self.limit or
                      cpu and self.slots >= 2 or raw and self.raw >= 1)
            if denied:
                self.counts[route + '_would_defer'] += 1
                # Range delivery stays available within its existing four
                # connections and 8 MiB slot ceiling.
                if self.enforced and route != 'indexed_read':
                    self.counts[route + '_deferred'] += 1
                    raise ResourceBusy()
            self.used += estimated
            self.slots += cpu
            self.raw += raw
            self.peak = max(self.peak, self.used + self.cache)
            self.counts[route] += 1
            if extended_raw:
                self.counts['cfr_extra_raw'] += 1
        try:
            yield
        finally:
            with self.lock:
                self.used -= estimated
                self.slots -= cpu
                self.raw -= raw

    def record_cfr_quote(self, payload):
        if LEGACY_RAW_LIMIT < payload <= VALIDATED_CFR_LIMIT:
            with self.lock:
                self.counts['cfr_raw_candidate'] += 1

    def record_payload(self, size):
        with self.lock:
            self.payload = max(self.payload, size)

    def record_intermediate(self, size):
        with self.lock:
            self.ffv1_bytes += size

    def record_cache(self, size):
        with self.lock:
            self.cache = size
            self.cache_peak = max(self.cache_peak, size)

    def record_runway(self, seconds):
        with self.lock:
            self.runway_ms = round(max(0, seconds) * 1000)

    def snapshot(self):
        with self.lock:
            return {'mode': 'enforced' if self.enforced else 'observe',
                    'performance_mode': self.performance, 'raw_limit_bytes': self.raw_limit,
                    'estimated_active_bytes': self.used, 'estimated_peak_bytes': self.peak,
                    'estimated_limit_bytes': self.limit, 'raw_payload_peak_bytes': self.payload,
                    'indexed_cache_bytes': self.cache, 'indexed_cache_peak_bytes': self.cache_peak,
                    'runway_ms': self.runway_ms, 'ffv1_intermediate_bytes': self.ffv1_bytes,
                    'counts': dict(self.counts)}
