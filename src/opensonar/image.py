"""R-Theta and XY image generator, from the frequency-steering principle (see docs/IMAGING.md).

Pipeline (everything from the file configuration, no tuned parameters):
  1. automatic resolution policy -> hop (samples/frame) and number of frames;
  2. per transducer: Hann STFT (256 points), |X| of bins 1..128 x per-beam gain,
     truncated to u16, shifted per bin by the chirp delay (spectrogram of the replica);
  3. per-pixel map: frequency-steering geometry (f = c / (4 d sin θ)),
     up to 2 sectors per pixel with blending weights in 1/32;
  4. rendering and 3x3 filter (default filter flags = 3).
"""
import copy
from dataclasses import dataclass
import hashlib
import threading
from collections import OrderedDict

import numpy as np

N_BEAMS = 128

# Image resolution policies (bvt_head.h BVTImageRes)
RES_OFF, RES_LOW, RES_MEDIUM, RES_HIGH, RES_AUTO = "off", "low", "medium", "high", "auto"
_RES_POLICY_HOP = {
    "auto": None, 4: None,
    "high": 0x19, 3: 0x19,
    "medium": 0x4C, 2: 0x4C,
    "low": 0xA6, 1: 0xA6,
    "off": 0x19, 0: 0x19,
}


@dataclass
class RangeProfile:
    """1D range-vs-bearing contour extracted from a ping (BVTRangeProfile parity)."""
    ranges: np.ndarray            # float32 (N,), metres; NaN where no echo exceeded threshold
    bearings: np.ndarray          # float32 (N,), degrees (+ clockwise viewed from above)
    intensities: np.ndarray       # uint16 (N,), 0 where invalid
    valid: np.ndarray             # bool (N,)
    threshold: int                # uint16 intensity threshold used
    start_range: float            # m, minimum detection range
    range_resolution: float       # m per range bin
    bearing_resolution: float     # deg per bearing step
    fov_min: float                # deg
    fov_max: float                # deg
    mode: str = "max"             # "max" (strongest return) or "first" (nearest return above threshold)

    @property
    def count(self):
        return int(self.ranges.size)

    def to_xy(self, valid_only=False):
        """Returns (x, y) in metres (x = starboard, y = forward)."""
        r = self.ranges[self.valid] if valid_only else self.ranges
        rad = np.deg2rad(self.bearings[self.valid] if valid_only else self.bearings)
        return (r * np.sin(rad)).astype(np.float32), (r * np.cos(rad)).astype(np.float32)

    def to_dict(self):
        return {
            "count": self.count,
            "threshold": int(self.threshold),
            "start_range": float(self.start_range),
            "range_resolution": float(self.range_resolution),
            "bearing_resolution": float(self.bearing_resolution),
            "fov_min": float(self.fov_min),
            "fov_max": float(self.fov_max),
            "mode": self.mode,
            "ranges": [None if not ok else round(float(v), 4) for v, ok in zip(self.ranges, self.valid)],
            "bearings": [round(float(v), 4) for v in self.bearings],
            "intensities": [int(v) for v in self.intensities],
        }


def _effective_head(head, sound_speed=None):
    """Returns `head` unchanged, or a shallow copy with an overridden sound speed (m/s)."""
    if sound_speed is None or float(sound_speed) <= 0 or float(sound_speed) == float(head.sound_speed):
        return head
    h = copy.copy(head)
    h.sound_speed = float(sound_speed)
    return h


def _resolve_hop(head, ping, res_policy=None, range_resolution=None):
    if range_resolution is not None and float(range_resolution) > 0:
        fs = head_fs(head)
        hop = int(round(float(range_resolution) * 2.0 * fs / float(head.sound_speed)))
        return max(1, min(N_FFT, hop))
    if res_policy is not None:
        key = res_policy.strip().lower() if isinstance(res_policy, str) else int(res_policy)
        if key not in _RES_POLICY_HOP:
            raise ValueError(f"unknown res_policy {res_policy!r} (use auto, high, medium, low, or off)")
        fixed = _RES_POLICY_HOP[key]
        if fixed is not None:
            return fixed
    return auto_hop(ping.range_start, ping.range_stop)


def hann_window(n):
    """Hann without the zero end points: 0.5 (1 - cos(2 pi i / (n + 1))), i = 1..n."""
    i = np.arange(1, n + 1)
    return 0.5 * (1.0 - np.cos(2.0 * np.pi * i / (n + 1)))


def beam_gain(table, n_beams=N_BEAMS):
    """Resamples the head gain table to n_beams points.

    Triangular-kernel regression with half-width h = 2.5/M (M = table size): each point i/M
    contributes to the targets j/n_beams with weight 1 - |dx|/h, normalized by the sum of the
    weights.
    """
    if table.size == 0:
        return np.ones(n_beams, np.float32)
    m = table.size
    xs = np.arange(m, dtype=np.float32) / np.float32(m)
    xd = np.arange(n_beams, dtype=np.float32) / np.float32(n_beams)
    h = np.float32(2.5 / m)
    dx = abs(xd[1] - xd[0])
    acc = np.zeros(n_beams, np.float32)
    weight = np.zeros(n_beams, np.float32)
    for xi, vi in zip(xs, table.astype(np.float32)):
        j0 = max(int(np.floor((xi - xd[0] - h) / dx)), 0)
        j1 = min(int(np.ceil((xi - xd[0] + h) / dx)), n_beams)
        for j in range(j0, j1):
            w = np.float32(1.0) - abs(xd[j] - xi) / h
            acc[j] += w * vi
            weight[j] += w
    return np.where(weight > 0, acc / np.where(weight > 0, weight, 1), acc)


N_FFT = 2 * N_BEAMS
F32 = np.float32


def auto_hop(range_start, range_stop):
    """Hop (samples per frame) of the automatic resolution policy."""
    span = F32(range_stop) - F32(range_start)
    if span >= 100.0:
        return 0xA6
    if span <= 5.0:
        return 0x19
    return int(((span - F32(5.0)) * F32(0.010526316) * F32(0.54999995) + F32(0.1)) * F32(256.0))


def head_fs(head):
    """Signal sampling rate (Hz): u32_a of HEAD_SETTINGS. The two transducer u32 values are the
    sector's upper/lower frequencies; in newer files the upper one equals fs."""
    return head.raw["u32_a"]


def _decimation(head, tr):
    return head.raw["u32_b"] // head_fs(head)


_HANN_CACHE = {}
_GAIN_CACHE = OrderedDict()
_DELAY_CACHE = OrderedDict()
_BOX_CACHE = OrderedDict()
_CACHE_LOCK = threading.Lock()


def _hann_f32(n=N_FFT):
    with _CACHE_LOCK:
        w = _HANN_CACHE.get(n)
    if w is None:
        w = hann_window(n).astype(F32)
        with _CACHE_LOCK:
            _HANN_CACHE[n] = w
    return w


def _beam_gain_cached(table, n_beams=N_BEAMS):
    key = (table.dtype.str, table.tobytes(), n_beams)
    with _CACHE_LOCK:
        v = _GAIN_CACHE.get(key)
        if v is not None:
            _GAIN_CACHE.move_to_end(key)
            return v
    v = beam_gain(table, n_beams).astype(F32)
    with _CACHE_LOCK:
        _GAIN_CACHE[key] = v
        while len(_GAIN_CACHE) > 32:
            _GAIN_CACHE.popitem(last=False)
    return v


def _replica_bin_delay_cached(head, tr):
    key = (head.pulse.tobytes(), int(head.raw["u32_b"]), int(head_fs(head)))
    with _CACHE_LOCK:
        v = _DELAY_CACHE.get(key)
        if v is not None:
            _DELAY_CACHE.move_to_end(key)
            return v
    v = replica_bin_delay(head, tr)
    with _CACHE_LOCK:
        _DELAY_CACHE[key] = v
        while len(_DELAY_CACHE) > 32:
            _DELAY_CACHE.popitem(last=False)
    return v


def replica_bin_delay(head, tr):
    """Per-bin delay (in units of the scale) and scale (s), from the replica spectrogram."""
    dec = _decimation(head, tr)
    rep = head.pulse.real.astype(F32)
    n = rep.size // dec
    x = np.concatenate([np.zeros(N_BEAMS, F32), rep[0:n * dec:dec], np.zeros(N_BEAMS, F32)])
    w = _hann_f32(N_FFT)
    hop = x.size // n
    need = (n - 1) * hop + N_FFT
    xp = x if x.size >= need else np.pad(x, (0, need - x.size))
    seg = np.lib.stride_tricks.as_strided(xp, shape=(n, N_FFT), strides=(hop * xp.strides[0], xp.strides[0]))
    power = (np.abs(np.fft.rfft(seg * w, axis=1)[:, 1:N_BEAMS + 1]) ** 2).T
    scale = (rep.size / head.raw["u32_b"]) / n
    return power.argmax(1) - n, scale


def expected_samples(head, ping, tr):
    """Number of samples the ping range requires: (stop - start) * 2 / c * fs."""
    return int((ping.range_stop - ping.range_start) * 2.0 / head.sound_speed * head_fs(head))


def centered_signal(head, ping, t, clipping_threshold=None, noise_threshold=None):
    """2048 - sample; a recorded ping shorter than its range is zero-padded at the end (live pings are
    used as they come, `Ping.pad_to_window`). Optional clipping/noise thresholds (0.0..1.0 of 12-bit
    half-scale) null out-of-range A/D samples before the STFT."""
    x = F32(2048.0) - ping.signals[t].astype(F32)
    if clipping_threshold is not None:
        c = float(clipping_threshold)
        if not 0.0 <= c <= 1.0:
            raise ValueError(f"clipping_threshold must be in 0.0..1.0 (got {clipping_threshold})")
        if c == 0.0:
            x.fill(F32(0.0))
        elif c < 1.0:
            x = np.where(np.abs(x) > F32(2048.0 * c), F32(0.0), x)
    if noise_threshold is not None:
        nt = float(noise_threshold)
        if not 0.0 <= nt <= 1.0:
            raise ValueError(f"noise_threshold must be in 0.0..1.0 (got {noise_threshold})")
        if nt >= 1.0:
            x.fill(F32(0.0))
        elif nt > 0.0:
            x = np.where(np.abs(x) < F32(2048.0 * nt), F32(0.0), x)
    n = expected_samples(head, ping, head.transducers[t]) if getattr(ping, "pad_to_window", True) else 0
    if x.size < n:
        x = np.concatenate([x, np.zeros(n - x.size, F32)])
    return x


def _signal_len(head, ping, t):
    n_sig = ping.signals[t].size
    if getattr(ping, "pad_to_window", True):
        return max(n_sig, expected_samples(head, ping, head.transducers[t]))
    return n_sig


def _sector_profile_fast(head, ping, t, frames, w, gain, idx, ok, clipping_threshold=None, noise_threshold=None):
    x = centered_signal(head, ping, t, clipping_threshold=clipping_threshold, noise_threshold=noise_threshold)
    hop = x.size // frames
    need = (frames - 1) * hop + N_FFT
    xp = x if x.size >= need else np.pad(x, (0, need - x.size))
    seg = np.lib.stride_tricks.as_strided(xp, shape=(frames, N_FFT), strides=(hop * xp.strides[0], xp.strides[0]))
    mag = np.abs(np.fft.rfft(seg * w, axis=1)[:, 1:N_BEAMS + 1]).astype(F32) * gain   # frames x beams
    mag = np.clip(mag, F32(0.0), F32(65535.0)).astype(np.uint16)
    out = np.zeros(N_BEAMS * frames, np.uint16)
    out[idx[ok]] = mag[ok]
    return out.reshape(N_BEAMS, frames)


def sector_profile(head, ping, t, frames, frame_rate):
    """u16 profile (beams x frames) of transducer t"""
    tr = head.transducers[t]
    w = _hann_f32(N_FFT)
    gain = _beam_gain_cached(head.normalization)
    delay, scale = _replica_bin_delay_cached(head, tr)
    shift = np.rint(delay * scale * frame_rate).astype(np.int64)
    base = frames * np.arange(N_BEAMS, dtype=np.int64) - shift
    idx = base[None, :] + np.arange(frames, dtype=np.int64)[:, None]
    ok = (idx >= 0) & (idx < N_BEAMS * frames)
    return _sector_profile_fast(head, ping, t, frames, w, gain, idx, ok)


def _sector_limits(head, tr):
    """Local angles (rad) at the extreme frequencies, with the sector sign."""
    s = -1.0 if tr.flags in (1, 0x11) else 1.0
    c, d = F32(head.sound_speed), F32(head.raw["f_a"])
    a_hi = np.arcsin(c / (F32(4.0) * d * F32(tr.high_freq)))
    a_lo = np.arcsin(c / (F32(4.0) * d * F32(tr.low_freq)))
    v = sorted((s * a_hi, s * a_lo))
    return s, F32(v[0]), F32(v[1])


def rtheta_geometry(head, ping, *, res_policy=None, range_resolution=None, sound_speed=None):
    """Frames, frame rate, start (s), resolution, number of rows and angular grid of the image."""
    head = _effective_head(head, sound_speed)
    fs = head_fs(head)
    hop = _resolve_hop(head, ping, res_policy=res_policy, range_resolution=range_resolution)
    frames = _signal_len(head, ping, 0) // hop
    if frames <= 0:
        raise ValueError("ping signal too short for range window")
    frame_rate = fs / hop
    pulse_duration = F32(head.pulse.size) / F32(head.raw["u32_b"])
    start = F32(2.0 * ping.range_start / head.sound_speed) + (F32(N_FFT // 2) / F32(fs) - pulse_duration)
    res = F32((ping.range_stop - ping.range_start) / frames)
    frame_shift = int(np.rint(start * frame_rate))
    if mapping_method(head) == 1:
        lims = []
        for tr in head.transducers:
            s, lo, hi = _sector_limits(head, tr)
            rot = np.deg2rad(tr.rotation[2])
            lims += [rot + lo, rot + hi]
        fov = (min(lims), max(lims))
    else:
        sec0 = method0_sectors(head)
        fov = (sec0[-1][0], sec0[0][1])
    cols = N_BEAMS * len(head.transducers)
    ang_step = (fov[1] - fov[0]) / cols
    angles = fov[0] + ang_step * np.arange(cols)
    rows = frames
    ranges = (rows - 1 - np.arange(rows) + frame_shift + 1) * res
    return dict(frames=frames, frame_rate=frame_rate, start=start, res=res, frame_res=res, frame_shift=frame_shift,
                rows=rows, cols=cols, angles=angles, ranges=ranges, fov=fov)


def rtheta_coordinates(geo):
    """(x, y) coordinates in metres of each R-Theta pixel."""
    R = geo["ranges"][:, None].astype(F32)
    th = geo["angles"][None, :].astype(F32)
    return R * np.sin(th), R * np.cos(th)


def rtheta_map(head, ping, geo, X=None, Y=None):
    """Per pixel: up to 2 entries (sector, beam, frame) and weights in 1/32.

    X, Y: pixel coordinates (default: the R-Theta grid of geo)."""
    if X is None:
        X, Y = rtheta_coordinates(geo)
    H, W = X.shape
    c, d = F32(head.sound_speed), F32(head.raw["f_a"])
    rmin, rmax = F32(head.range_min), F32(head.range_max)
    n = len(head.transducers)
    ok_all = np.empty((n, H, W), bool)
    beam_all = np.empty((n, H, W), np.int16)
    frame_all = np.empty((n, H, W), np.int32)
    fs = F32(head_fs(head))
    for i, tr in enumerate(head.transducers):
        s, lo, hi = _sector_limits(head, tr)
        rot = F32(np.deg2rad(tr.rotation[2]))
        dx, dy = X - F32(tr.position[0]), Y - F32(tr.position[1])
        xr = np.cos(rot) * dx - np.sin(rot) * dy
        yr = np.sin(rot) * dx + np.cos(rot) * dy
        rl = np.sqrt(xr * xr + yr * yr)
        ang = np.arctan2(xr, yr).astype(F32)
        with np.errstate(all="ignore"):
            f = c / (F32(4.0) * d * np.sin(s * ang).astype(F32))
            beam = N_BEAMS - np.rint((f - fs / 2) / (fs / N_FFT))
        frame = np.rint(rl / geo.get("frame_res", geo["res"])) - geo["frame_shift"]
        ok_all[i] = (rl >= rmin) & (rl <= rmax) & (ang >= lo) & (ang <= hi) & (beam > 0) & (beam < N_BEAMS) \
            & (frame >= 0) & (frame < geo["frames"])
        beam_all[i] = np.clip(np.nan_to_num(beam, nan=0.0, posinf=0.0, neginf=0.0), -1, N_BEAMS).astype(np.int16)
        frame_all[i] = frame.astype(np.int32)
    # Scan: per pixel keep up to 2 valid sectors; vectorized when at most 2 sectors overlap (the
    # common case, where the blending weights are symmetric in slot order), falling back to the
    # row-stateful circular scan only on rows with >2 simultaneous sectors.
    ent = np.full((H, W, 2), -1, np.int64)
    beams = np.zeros((H, W, 2), np.int64)
    c_sum = ok_all.sum(0)
    count = np.minimum(c_sum, 2).astype(np.int64)
    m1 = c_sum >= 1
    if np.any(m1):
        rr, cc = np.nonzero(m1)
        t0 = np.argmax(ok_all[:, rr, cc], axis=0)
        b0 = beam_all[t0, rr, cc].astype(np.int64)
        f0 = frame_all[t0, rr, cc].astype(np.int64)
        ent[rr, cc, 0] = (t0 << 22) + f0 * N_BEAMS + b0
        beams[rr, cc, 0] = b0
    m2 = c_sum == 2
    if np.any(m2):
        rr, cc = np.nonzero(m2)
        t1 = (n - 1) - np.argmax(ok_all[::-1, rr, cc], axis=0)
        b1 = beam_all[t1, rr, cc].astype(np.int64)
        f1 = frame_all[t1, rr, cc].astype(np.int64)
        ent[rr, cc, 1] = (t1 << 22) + f1 * N_BEAMS + b1
        beams[rr, cc, 1] = b1
    for r in np.flatnonzero((c_sum > 2).any(1)):
        start = n - 1 if r % 2 == 0 else 0
        okr = ok_all[:, r, :]
        for col in np.where(okr.any(0))[0]:
            found = 0
            t = start
            for _ in range(n):
                if t >= n:
                    t = 0
                if okr[t, col]:
                    ent[r, col, found] = (t << 22) + int(frame_all[t, r, col]) * N_BEAMS + int(beam_all[t, r, col])
                    beams[r, col, found] = int(beam_all[t, r, col])
                    found += 1
                    start = t
                    if found > 1:
                        break
                t += 1
            count[r, col] = found
    # weights: beam favoured by the normalized range; near=0, far=128, exponents 1
    weights = np.zeros((H, W, 2), np.int64)
    two = count == 2
    if np.any(two):
        radius = np.sqrt(X[two] * X[two] + Y[two] * Y[two])
        byte_r = (np.rint(F32(256.0) * (radius / rmax)).astype(np.int64)) & 0xFF
        fav = (byte_r.astype(F32) * F32(1.0 / 256.0) * F32(128.0)).astype(np.int64)
        diff = (beams[two] & 0xFF) - fav[:, None]
        diff[diff == 0] = 1
        w = F32(1.0) / np.abs(diff).astype(F32)           # 1/|d| in float32
        inv = F32(1.0) / w.sum(-1, keepdims=True).astype(F32)
        # product in extended precision (x87) and truncation (rounding mode = truncate)
        weights[two] = np.trunc(32.0 * w.astype(np.float64) * inv.astype(np.float64)).astype(np.int64)
    return ent, count, weights


def sector_box(head, n_points=2001):
    """Bounding box (x_min, x_max, y_min, y_max) of the sector fans, with the head range."""
    xs, ys = [], []
    for tr in head.transducers:
        _, lo, hi = _sector_limits(head, tr)
        rot = np.deg2rad(tr.rotation[2])
        a = np.linspace(lo, hi, n_points)
        for r in (head.range_min, head.range_max):
            xl, yl = r * np.sin(a), r * np.cos(a)
            xs.append(np.cos(rot) * xl + np.sin(rot) * yl + tr.position[0])
            ys.append(-np.sin(rot) * xl + np.cos(rot) * yl + tr.position[1])
    xs, ys = np.concatenate(xs), np.concatenate(ys)
    return xs.min(), xs.max(), ys.min(), ys.max()


def _sector_box_cached(head, n_points=2001):
    trs = tuple((t.high_freq, t.low_freq, t.flags, tuple(t.position), tuple(t.rotation)) for t in head.transducers)
    key = (head.sound_speed, float(head.raw["f_a"]), float(head.range_min), float(head.range_max), trs, n_points)
    with _CACHE_LOCK:
        v = _BOX_CACHE.get(key)
        if v is not None:
            _BOX_CACHE.move_to_end(key)
            return v
    v = sector_box(head, n_points)
    with _CACHE_LOCK:
        _BOX_CACHE[key] = v
        while len(_BOX_CACHE) > 32:
            _BOX_CACHE.popitem(last=False)
    return v


def xy_geometry(head, ping, crop=False, *, res_policy=None, range_resolution=None, xy_size=None, sound_speed=None):
    """Size, origin and pixel coordinates of the XY (fan) image.
    crop=True keeps only the window of pixels within the ping's stop range (the full image covers
    the head's maximum range): the same pixels as the full image, without computing the rest.
    xy_size=(width, height) sets a preferred pixel size while preserving aspect ratio (0 = unconstrained)."""
    head = _effective_head(head, sound_speed)
    geo = rtheta_geometry(head, ping, res_policy=res_policy, range_resolution=range_resolution)
    res = geo["res"]
    if mapping_method(head) == 1:
        xmin, xmax, ymin, ymax = _sector_box_cached(head)
    else:                                # method 0
        half = geo["fov"][1]
        xmax = float(np.sin(half) * head.range_max)
        xmin, ymin, ymax = -xmax, 0.0, float(head.range_max)
    if xy_size is not None:
        req_w, req_h = int(xy_size[0] or 0), int(xy_size[1] or 0)
        if req_w < 0 or req_h < 0:
            raise ValueError(f"xy_size dimensions must be >= 0 (got {xy_size!r})")
        if req_w > 0 or req_h > 0:
            if crop:
                span_y = max(min(float(ymax), float(ping.range_stop)) - max(float(ymin), -float(ping.range_stop)), 1e-6)
                span_x = max(min(float(xmax), float(ping.range_stop)) - max(float(xmin), -float(ping.range_stop)), 1e-6)
            else:
                span_x, span_y = max(float(xmax - xmin), 1e-6), max(float(ymax - ymin), 1e-6)
            if req_w > 0 and req_h > 0:
                res = F32(max(span_x / req_w, span_y / req_h))
            elif req_h > 0:
                res = F32(span_y / req_h)
            else:
                res = F32(span_x / req_w)
    cols = int(np.ceil((xmax - xmin) / res))
    rows = int(np.ceil((ymax - ymin) / res))
    origin_col = int(np.trunc(-xmin / res))
    origin_row = int(np.trunc(ymax / res))
    r0, c0 = 0, 0
    if crop:
        k = int(np.ceil(float(ping.range_stop) / res)) + 1
        r0, c0 = max(origin_row - k, 0), max(origin_col - k, 0)
        rows, cols = min(origin_row + k + 1, rows) - r0, min(origin_col + k + 1, cols) - c0
        origin_row, origin_col = origin_row - r0, origin_col - c0
    x1d = ((np.arange(cols) - origin_col) * res).astype(F32)
    y1d = ((origin_row - np.arange(rows)) * res).astype(F32)
    X = np.broadcast_to(x1d[None, :], (rows, cols))
    Y = np.broadcast_to(y1d[:, None], (rows, cols))
    return dict(geo, res=res, rows_xy=rows, cols_xy=cols, origin_col=origin_col, origin_row=origin_row, X=X, Y=Y)


def rtheta(head, ping, smooth=True, *, res_policy=None, range_resolution=None,
           clipping_threshold=None, noise_threshold=None, sound_speed=None):
    """u16 R-Theta image (3x3 filter included; smooth=False skips the filter)."""
    head = _effective_head(head, sound_speed)
    geo = rtheta_geometry(head, ping, res_policy=res_policy, range_resolution=range_resolution)
    grid_id = ("rtheta", int(geo["rows"]), int(geo["cols"]), tuple(float(v) for v in geo["fov"]))
    return _render(head, ping, geo, None, None, smooth=smooth, grid_id=grid_id,
                   clipping_threshold=clipping_threshold, noise_threshold=noise_threshold), geo


def xy(head, ping, smooth=True, crop=False, *, res_policy=None, range_resolution=None,
       xy_size=None, clipping_threshold=None, noise_threshold=None, sound_speed=None):
    """u16 XY (fan) image; row 0 = maximum y, sonar origin at geo['origin_row'/'origin_col'].
    smooth=False skips the 3x3 mean; crop=True renders only the window within the ping's stop range."""
    head = _effective_head(head, sound_speed)
    geo = xy_geometry(head, ping, crop, res_policy=res_policy, range_resolution=range_resolution, xy_size=xy_size)
    grid_id = ("xy", int(geo["rows_xy"]), int(geo["cols_xy"]), int(geo["origin_row"]), int(geo["origin_col"]))
    return _render(head, ping, geo, geo["X"], geo["Y"], smooth=smooth, grid_id=grid_id,
                   clipping_threshold=clipping_threshold, noise_threshold=noise_threshold), geo


def range_profile_from_rtheta(img, ranges, angles_rad, *, threshold=1000, start_range=0.0, mode="max"):
    """Extracts a 1D RangeProfile from any R-Theta image (row 0 = far range, row -1 = near range)."""
    if mode not in ("max", "first"):
        raise ValueError(f"range_profile mode must be 'max' or 'first' (got {mode!r})")
    thr = max(0, min(int(threshold), 65535))
    r_arr = np.asarray(ranges, dtype=np.float32)
    a_deg = np.rad2deg(np.asarray(angles_rad, dtype=np.float32))
    img_u16 = np.asarray(img, dtype=np.uint16)
    n_rows, n_cols = img_u16.shape
    mask = (img_u16 >= thr) & (r_arr[:, None] >= np.float32(start_range))
    valid = mask.any(axis=0)
    out_r = np.full(n_cols, np.nan, dtype=np.float32)
    out_i = np.zeros(n_cols, dtype=np.uint16)
    if np.any(valid):
        cols = np.flatnonzero(valid)
        if mode == "max":
            masked_vals = np.where(mask[:, cols], img_u16[:, cols], 0)
            row_idx = np.argmax(masked_vals, axis=0)
        else:
            # rows decrease in range (row 0 = far, row -1 = near), so nearest valid row is the last True
            rev_idx = np.argmax(mask[::-1, cols], axis=0)
            row_idx = (n_rows - 1) - rev_idx
        out_r[cols] = r_arr[row_idx]
        out_i[cols] = img_u16[row_idx, cols]
    r_res = float(abs(r_arr[0] - r_arr[-1]) / max(n_rows - 1, 1)) if n_rows > 1 else 0.0
    b_res = float(abs(a_deg[-1] - a_deg[0]) / max(n_cols - 1, 1)) if n_cols > 1 else 0.0
    fov_min = float(min(a_deg[0], a_deg[-1])) if n_cols else 0.0
    fov_max = float(max(a_deg[0], a_deg[-1])) if n_cols else 0.0
    return RangeProfile(
        ranges=out_r, bearings=a_deg, intensities=out_i, valid=valid,
        threshold=thr, start_range=float(start_range), range_resolution=r_res,
        bearing_resolution=b_res, fov_min=fov_min, fov_max=fov_max, mode=mode,
    )


def range_profile(head, ping, *, threshold=1000, start_range=0.0, mode="max", smooth=True,
                  res_policy=None, range_resolution=None, clipping_threshold=None,
                  noise_threshold=None, sound_speed=None):
    """Computes a 1D RangeProfile (range + intensity per bearing) for a raw-signal ping."""
    img, geo = rtheta(head, ping, smooth=smooth, res_policy=res_policy, range_resolution=range_resolution,
                      clipping_threshold=clipping_threshold, noise_threshold=noise_threshold,
                      sound_speed=sound_speed)
    return range_profile_from_rtheta(img, geo["ranges"], geo["angles"],
                                     threshold=threshold, start_range=start_range, mode=mode)


def mapping_method(head):
    """Image mapping method: 1 if the first transducer has its own orientation
    (record 0x11 subtype 6); 0 (older sector layout) otherwise."""
    return 1 if head.transducers and head.transducers[0].oriented else 0


def _absolute_limits(head, tr, invert=False):
    """(inner, outer) in rad: asin(c / (4 d f)) at the two transducer frequencies."""
    c, d = F32(head.sound_speed), F32(head.raw["f_a"])
    a = np.arcsin(c / (F32(4.0) * d * F32(tr.high_freq)))
    b = np.arcsin(c / (F32(4.0) * d * F32(tr.low_freq)))
    return (b, a) if invert else (a, b)


def method0_sectors(head, invert=False):
    """Side-by-side sectors centred on 0: [(θ0, θ1, transducer)], from the largest angle down."""
    widths = [abs(o - i) for i, o in (_absolute_limits(head, tr, invert) for tr in head.transducers)]
    current = F32(sum(widths) / 2)
    out = []
    for w, tr in zip(widths, head.transducers):
        out.append((F32(current - w), F32(current), tr))
        current = F32(current - w)
    return out


def method0_map(head, ping, geo, X, Y, invert=False):
    """Method 0 map: one sector per pixel, no rotation and no blending."""
    H, W = X.shape
    c, d = F32(head.sound_speed), F32(head.raw["f_a"])
    R = np.sqrt(X * X + Y * Y).astype(F32)
    th = np.arctan2(X, Y).astype(F32)
    rmin, rmax = F32(head.range_min), F32(head.range_max)
    ent = np.full((H, W, 2), -1, np.int64)
    count = np.zeros((H, W), np.int64)
    free = np.ones((H, W), bool)
    for t, (t0, t1, tr) in enumerate(method0_sectors(head, invert)):
        inside = free & (th >= t0) & (th <= t1)
        free &= ~inside                      # the first sector containing the angle takes the pixel
        inner, outer = _absolute_limits(head, tr, invert)
        if tr.flags in (0, 0x10):
            phi = inner + (th - t0)
        else:
            phi = outer - (th - t0)
        fs = F32(head_fs(head))
        with np.errstate(all="ignore"):
            f = c / (F32(4.0) * d * np.sin(phi).astype(F32))
            beam = N_BEAMS - np.rint((f - fs / 2) / (fs / N_FFT))
        frame = np.rint(R / geo.get("frame_res", geo["res"])) - geo["frame_shift"]
        ok = inside & (R >= rmin) & (R <= rmax) & (beam > 0) & (beam < N_BEAMS) \
            & (frame >= 0) & (frame < geo["frames"])
        beam = np.nan_to_num(beam).astype(np.int64)
        ent[..., 0] = np.where(ok, (t << 22) + frame.astype(np.int64) * N_BEAMS + beam, ent[..., 0])
        count = np.where(ok, 1, count)
    return ent, count, np.zeros((H, W, 2), np.int64)


_MAPS = OrderedDict()      # geometric map cache: depends on configuration and range, not on the signal
_MAPS_MAX = 4
_MAPS_LOCK = threading.Lock()   # the window and the acquisition thread (NPZ) render at the same time


def _map_key(head, geo, X, Y, grid_id=None):
    h = hashlib.blake2b(digest_size=16)
    trs = tuple((t.index, t.high_freq, t.low_freq, t.flags, tuple(t.position), tuple(t.rotation), t.oriented)
                for t in head.transducers)
    shape = (int(geo["rows"]), int(geo["cols"])) if X is None else X.shape
    h.update(repr((mapping_method(head), head.sound_speed, int(head_fs(head)), float(head.raw["f_a"]),
                   float(head.range_min), float(head.range_max), trs, float(geo["res"]),
                   float(geo.get("frame_res", geo["res"])), int(geo["frames"]),
                   int(geo["frame_shift"]), shape, grid_id)).encode())
    if grid_id is None:
        for v in (geo["ranges"], geo["angles"], X, Y):
            h.update(np.ascontiguousarray(v).tobytes())
    return h.digest()


def _map(head, ping, geo, X, Y, grid_id=None):
    """Precomputed flat active pixel lookup tables for fast rendering, cached."""
    key = _map_key(head, geo, X, Y, grid_id)
    with _MAPS_LOCK:
        if key in _MAPS:
            _MAPS.move_to_end(key)
            return _MAPS[key]
    if X is None:
        X, Y = rtheta_coordinates(geo)
    if mapping_method(head) == 1:
        ent, count, weights = rtheta_map(head, ping, geo, X, Y)
    else:
        ent, count, weights = method0_map(head, ping, geo, X, Y)
    F, n_tr = geo["frames"], len(head.transducers)
    null = n_tr * N_BEAMS * F                # position of a zero appended after the profiles
    gs = []
    for e in (ent[..., 0], ent[..., 1]):
        t = np.maximum(e >> 22, 0)
        idx = e & 0x3FFFFF
        g = t * (N_BEAMS * F) + (idx % N_BEAMS) * F + idx // N_BEAMS     # profile t, beam, frame
        gs.append(np.where((e >= 0) & (t < n_tr), g, null).astype(np.int32).ravel())
    c_flat = count.ravel()
    idx1 = np.flatnonzero(c_flat == 1)
    idx2 = np.flatnonzero(c_flat == 2)
    g0_1 = gs[0][idx1]
    g0_2 = gs[0][idx2]
    g1_2 = gs[1][idx2]
    w0_2 = (weights[..., 0].ravel()[idx2] / F32(32.0)).astype(F32)
    w1_2 = (weights[..., 1].ravel()[idx2] / F32(32.0)).astype(F32)
    value = (X.shape, idx1, g0_1, idx2, g0_2, g1_2, w0_2, w1_2)
    with _MAPS_LOCK:
        _MAPS[key] = value
        while len(_MAPS) > _MAPS_MAX:
            _MAPS.popitem(last=False)
    return value


def _compute_profiles(head, ping, geo, clipping_threshold=None, noise_threshold=None):
    F = geo["frames"]
    n_tr = len(head.transducers)
    if not n_tr:
        return []
    w = _hann_f32(N_FFT)
    gain = _beam_gain_cached(head.normalization)
    delay, scale = _replica_bin_delay_cached(head, head.transducers[0])
    shift = np.rint(delay * scale * geo["frame_rate"]).astype(np.int64)
    base = F * np.arange(N_BEAMS, dtype=np.int64) - shift
    idx = base[None, :] + np.arange(F, dtype=np.int64)[:, None]
    ok = (idx >= 0) & (idx < N_BEAMS * F)
    return [_sector_profile_fast(head, ping, t, F, w, gain, idx, ok,
                                 clipping_threshold=clipping_threshold,
                                 noise_threshold=noise_threshold) for t in range(n_tr)]


def _render(head, ping, geo, X, Y, smooth=True, grid_id=None, clipping_threshold=None, noise_threshold=None,
            profiles=None):
    if profiles is None:
        profiles = _compute_profiles(head, ping, geo, clipping_threshold=clipping_threshold,
                                     noise_threshold=noise_threshold)
    shape, idx1, g0_1, idx2, g0_2, g1_2, w0_2, w1_2 = _map(head, ping, geo, X, Y, grid_id)
    allp_u16 = np.concatenate([p.ravel() for p in profiles] + [np.zeros(1, np.uint16)])
    img = np.zeros(shape[0] * shape[1], np.uint16)
    img[idx1] = allp_u16[g0_1]
    if idx2.size:
        allp_f32 = allp_u16.astype(F32)
        acc = (allp_f32[g0_2] * w0_2).astype(np.int32) + (allp_f32[g1_2] * w1_2).astype(np.int32)
        img[idx2] = (acc & 0xFFFF).astype(np.uint16)
    img = img.reshape(shape)
    return box3x3(img) if smooth else img


def render_kinds(head, ping, kinds=("xy",), smooth=True, crop=False, *, res_policy=None, range_resolution=None,
                 xy_size=None, clipping_threshold=None, noise_threshold=None, sound_speed=None):
    """Renders one or more kinds ('xy', 'rtheta') sharing a single STFT pass across kinds."""
    head = _effective_head(head, sound_speed)
    base_geo = rtheta_geometry(head, ping, res_policy=res_policy, range_resolution=range_resolution)
    profiles = _compute_profiles(head, ping, base_geo, clipping_threshold=clipping_threshold,
                                 noise_threshold=noise_threshold)
    out = []
    for kind in kinds:
        if kind == "xy":
            geo = xy_geometry(head, ping, crop, res_policy=res_policy, range_resolution=range_resolution,
                              xy_size=xy_size)
            grid_id = ("xy", int(geo["rows_xy"]), int(geo["cols_xy"]), int(geo["origin_row"]), int(geo["origin_col"]))
            img = _render(head, ping, geo, geo["X"], geo["Y"], smooth=smooth, grid_id=grid_id, profiles=profiles)
            out.append(("xy", img, geo))
        elif kind == "rtheta":
            grid_id = ("rtheta", int(base_geo["rows"]), int(base_geo["cols"]),
                       tuple(float(v) for v in base_geo["fov"]))
            img = _render(head, ping, base_geo, None, None, smooth=smooth, grid_id=grid_id, profiles=profiles)
            out.append(("rtheta", img, base_geo))
        else:
            raise ValueError(f"unknown image kind: {kind!r}")
    return out


def box3x3(img):
    """3x3 mean: integer sum of the 9 neighbours / 9; borders copied (separable 2-pass)."""
    out = img.copy()
    h, w = img.shape
    if h < 3 or w < 3:
        return out
    a = img.astype(np.int32)
    horiz = a[:, 0:w - 2] + a[:, 1:w - 1]
    horiz += a[:, 2:w]
    s = horiz[0:h - 2, :] + horiz[1:h - 1, :]
    s += horiz[2:h, :]
    out[1:-1, 1:-1] = (s // 9).astype(img.dtype)
    return out
