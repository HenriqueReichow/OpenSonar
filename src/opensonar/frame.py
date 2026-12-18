"""Common frame for every sonar family: beamformed intensities on a (range, beam angle) grid.

Families that beamform in hardware hand out frames directly; families that deliver raw signals
(P900/M900) build one from their R-Theta image. Everything downstream (XY image, 3D) only needs this.
"""
from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import threading

import numpy as np

_XY_CACHE = OrderedDict()
_XY_CACHE_MAX = 8
_XY_CACHE_LOCK = threading.Lock()


@dataclass
class Frame:
    number: int
    timestamp: float              # Unix s (UTC)
    intensity: np.ndarray         # (samples, beams); row 0 = nearest range, column 0 = first angle
    ranges: np.ndarray            # m, one per row, increasing
    beam_angles: np.ndarray       # rad, one per column, increasing; 0 = straight ahead, + = starboard
    sound_speed: float            # m/s
    vertical_fov: float = None    # rad, elevation aperture of the beams; None when unknown
    raw_header: bytes = None      # the frame header as the sonar wrote it, to record the frame back

    @property
    def n_samples(self):
        return self.intensity.shape[0]

    @property
    def n_beams(self):
        return self.intensity.shape[1]

    # the fields of a raw-signal ping that the service, recording and display read
    tz_offset = 0
    signals = signals_q = ()

    @property
    def range_start(self):
        return float(self.ranges[0])

    @property
    def range_stop(self):
        return float(self.ranges[-1])

    @property
    def res(self):
        """Range step in m."""
        return float((self.ranges[-1] - self.ranges[0]) / max(len(self.ranges) - 1, 1))


def from_rtheta(ping, img, geo, sound_speed):
    """Frame from an R-Theta image (image.rtheta), whose row 0 is the far range."""
    return Frame(number=ping.number, timestamp=ping.timestamp, intensity=img[::-1],
                 ranges=np.asarray(geo["ranges"], dtype=np.float64)[::-1],
                 beam_angles=np.asarray(geo["angles"], dtype=np.float64), sound_speed=float(sound_speed))


def to_rtheta(frame):
    """(R-Theta image, geometry) in the layout of image.rtheta: row 0 = far range."""
    return frame.intensity[::-1].astype(np.uint16), dict(res=frame.res, rows=frame.n_samples, cols=frame.n_beams,
                                       ranges=frame.ranges[::-1], angles=frame.beam_angles)


def render(config, ping, kind="xy", smooth=True, crop=False, *, res_policy=None, range_resolution=None,
           xy_size=None, clipping_threshold=None, noise_threshold=None, sound_speed=None):
    """(image, geometry) of a raw-signal ping (with its head configuration) or of a Frame."""
    if isinstance(ping, Frame):
        if kind not in ("xy", "rtheta"):
            raise ValueError(f"unknown image kind: {kind!r}")
        fr = ping
        if sound_speed is not None and float(sound_speed) > 0 and fr.sound_speed > 0:
            scale = float(sound_speed) / float(fr.sound_speed)
            fr = Frame(fr.number, fr.timestamp, fr.intensity, fr.ranges * scale, fr.beam_angles,
                       float(sound_speed), fr.vertical_fov, fr.raw_header)
        if kind == "rtheta":
            return to_rtheta(fr)
        res = range_resolution
        if res is None and xy_size is not None:
            req_w, req_h = int(xy_size[0] or 0), int(xy_size[1] or 0)
            if req_w > 0 or req_h > 0:
                r_max = float(fr.ranges[-1])
                span_y = max(r_max - min(0.0, r_max * float(np.cos(fr.beam_angles[0])),
                                         r_max * float(np.cos(fr.beam_angles[-1]))), 1e-6)
                span_x = max(r_max * (max(float(np.sin(fr.beam_angles[-1])), 0.0) -
                                      min(float(np.sin(fr.beam_angles[0])), 0.0)), 1e-6)
                if req_w > 0 and req_h > 0:
                    res = max(span_x / req_w, span_y / req_h)
                elif req_h > 0:
                    res = span_y / req_h
                else:
                    res = span_x / req_w
        return to_xy(fr, resolution=res)
    from . import image
    if kind == "xy":
        return image.xy(config, ping, smooth, crop, res_policy=res_policy, range_resolution=range_resolution,
                        xy_size=xy_size, clipping_threshold=clipping_threshold, noise_threshold=noise_threshold,
                        sound_speed=sound_speed)
    if kind == "rtheta":
        return image.rtheta(config, ping, smooth, res_policy=res_policy, range_resolution=range_resolution,
                            clipping_threshold=clipping_threshold, noise_threshold=noise_threshold,
                            sound_speed=sound_speed)
    raise ValueError(f"unknown image kind: {kind!r}")


def _xy_map(r, th, res):
    h = hashlib.blake2b(digest_size=16)
    h.update(repr((len(r), len(th), float(res))).encode())
    h.update(np.ascontiguousarray(r, np.float64).tobytes())
    h.update(np.ascontiguousarray(th, np.float64).tobytes())
    key = h.digest()
    with _XY_CACHE_LOCK:
        v = _XY_CACHE.get(key)
        if v is not None:
            _XY_CACHE.move_to_end(key)
            return v
    r_max = float(r[-1])
    x_lo = r_max * min(float(np.sin(th[0])), 0.0)
    x_hi = r_max * max(float(np.sin(th[-1])), 0.0)
    if th[0] < -np.pi / 2:
        x_lo = -r_max
    if th[-1] > np.pi / 2:
        x_hi = r_max
    y_hi = r_max
    y_lo = min(0.0, r_max * float(np.cos(th[0])), r_max * float(np.cos(th[-1])))
    cols = int(np.ceil((x_hi - x_lo) / res)) + 1
    rows = int(np.ceil((y_hi - y_lo) / res)) + 1
    origin_col = int(np.rint(-x_lo / res))
    origin_row = int(np.rint(y_hi / res))
    X = x_lo + res * np.arange(cols)[None, :]
    Y = y_hi - res * np.arange(rows)[:, None]
    R = np.hypot(X, Y)
    T = np.arctan2(X, Y)
    ri = np.rint(np.interp(R, r, np.arange(len(r)), left=-1, right=-1)).astype(np.int32)
    ti = np.rint(np.interp(T, th, np.arange(len(th)), left=-1, right=-1)).astype(np.int32)
    inside = (ri >= 0) & (ti >= 0)
    dst_idx = np.flatnonzero(inside).astype(np.int32)
    src_idx = (ri[inside] * len(th) + ti[inside]).astype(np.int32)
    v = (rows, cols, origin_row, origin_col, X, Y, dst_idx, src_idx)
    with _XY_CACHE_LOCK:
        _XY_CACHE[key] = v
        while len(_XY_CACHE) > _XY_CACHE_MAX:
            _XY_CACHE.popitem(last=False)
    return v


def to_xy(frame, resolution=None):
    """(u16 XY image, geometry) by nearest-neighbour lookup: row 0 = maximum y, sonar origin at
    geo['origin_row'/'origin_col']; pixels outside the fan are 0. resolution in m/pixel
    (default: the range step)."""
    r, th = frame.ranges, frame.beam_angles
    if len(r) == 0 or len(th) == 0:
        raise ValueError("empty frame ranges or beam_angles")
    res = float(resolution or frame.res)
    if res <= 0:
        raise ValueError(f"invalid resolution: {res}")
    rows, cols, origin_row, origin_col, X, Y, dst_idx, src_idx = _xy_map(r, th, res)
    out = np.zeros(rows * cols, dtype=np.uint16)
    out[dst_idx] = np.ascontiguousarray(frame.intensity, dtype=np.uint16).ravel()[src_idx]
    out = out.reshape(rows, cols)
    geo = dict(res=res, rows=rows, cols=cols, rows_xy=rows, cols_xy=cols,
               origin_row=origin_row, origin_col=origin_col, X=X, Y=Y)
    return out, geo
