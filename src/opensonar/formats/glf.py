""".glf recordings (docs/GLF_FORMAT.md): a ZIP archive holding a .cfg (XML settings) and a .dat log
of records. Each record has a 21-byte header; image records carry a zlib-compressed u8 image
(ranges × beams), a table of beam bearings and the sample rate that sets the range step.

Checked: image records of versions 2 and 3, uncompressed ranges, against real recordings. Other
records (status…) are skipped.
"""
import struct
import zipfile
import zlib

import numpy as np

from ..frame import Frame
from ..son import OpenSonarError

HEADER = 21                         # '*', version, u32, f64 time, u8 type, u16 device, u16 node, u16 spare
IMAGE = 0
# image header after the record header: version 2 has no field at 24, version 3 has a u16 there
IMAGE_FIELDS = "<HHHIIHII"          # ?, 0xEFEF, image version, range start, range end, range compression,
                                    # bearing start, bearing end
TAIL = struct.Struct("<IIfdHfhBBBBH")   # after the bearings; ends with 0xDEDE
TAIL_FIELDS = ("state", "sample_rate", "aperture", "tx_time", "ping_flags", "sound_speed", "gain",
               "chirp", "sonar_type", "platform", "spare", "end")


class GlfError(OpenSonarError):
    pass


def _record_ok(d, p, device):
    return (p + HEADER <= len(d) and d[p] == 0x2A and d[p + 1] in (1, 2)
            and d[p + 15:p + 17] == device)


def index(d):
    """Offsets of the image records of a .dat log."""
    found, o = [], 0
    device = d[15:17]
    while len(d) - o >= HEADER:
        if not _record_ok(d, o, device):
            raise GlfError(f"no record at byte {o}")
        if d[o + 14] != IMAGE:                      # skip: the next record header of the same device
            p = d.find(b"*", o + HEADER)
            while p >= 0 and not _record_ok(d, p, device):
                p = d.find(b"*", p + 1)
            o = p if p >= 0 else len(d)
            continue
        found.append(o)
        o = _image(d, o)[0]
    return found


def _image(d, o):
    """(end offset, fields, data offset, compressed size, number of beams) of the image record at o."""
    img_hdr = struct.calcsize(IMAGE_FIELDS)
    if o + HEADER + img_hdr > len(d):
        raise GlfError(f"image record at byte {o}: truncated header")
    _, magic, ver, r0, r1, rc, b0, b1 = struct.unpack_from(IMAGE_FIELDS, d, o + HEADER)
    if magic != 0xEFEF or ver not in (2, 3):
        raise GlfError(f"image record at byte {o}: version {ver} is not read")
    if rc != 1:
        raise GlfError(f"image record at byte {o}: range compression {rc} is not read")
    if r1 <= r0 or b1 <= b0:
        raise GlfError(f"image record at byte {o}: invalid range/beam bounds ({r0}..{r1}, {b0}..{b1})")
    at = o + HEADER + img_hdr + (2 if ver == 3 else 0)
    if at + 4 > len(d):
        raise GlfError(f"image record at byte {o}: truncated payload size")
    size = struct.unpack_from("<I", d, at)[0]
    nb = b1 - b0
    end = at + 4 + size + nb * 8 + TAIL.size
    if end <= o or end > len(d):
        raise GlfError(f"image record at byte {o}: invalid record end {end} (len {len(d)})")
    tail = dict(zip(TAIL_FIELDS, TAIL.unpack_from(d, end - TAIL.size)))
    if tail["end"] != 0xDEDE:
        raise GlfError(f"image record at byte {o}: no end mark")
    return end, dict(tail, range_start=r0, range_end=r1), at + 4, size, nb


class GlfFile:
    """Read-only .glf recording. The .dat log is held in memory; frames are decoded on demand."""

    def __init__(self, path):
        self.path = path
        try:
            with zipfile.ZipFile(path) as z:
                dat = [n for n in z.namelist() if n.endswith(".dat")]
                if len(dat) != 1:
                    raise GlfError(f"{path}: {len(dat)} .dat logs in the archive, expected 1")
                self._d = z.read(dat[0])
        except zipfile.BadZipFile:
            raise GlfError(f"{path}: not a .glf file") from None
        self._index = index(self._d)
        if not self._index:
            raise GlfError(f"{path}: no image records (only status records)")
        self.n_frames = len(self._index)
        self.serial = struct.unpack_from("<H", self._d, 15)[0] if self._d else 0
        self.first = self.frame(0)
        self.model = f"type {self._tail0['sonar_type']}, {self.first.n_beams} beams"

    def frame(self, i):
        """Frame i as an opensonar.frame.Frame."""
        if not self._d:
            raise GlfError("file is closed")
        if not 0 <= i < self.n_frames:
            raise GlfError(f"frame {i} out of range 0..{self.n_frames - 1}")
        o = self._index[i]
        _, h, at, size, nb = _image(self._d, o)
        if i == 0:
            self._tail0 = h
        n = h["range_end"] - h["range_start"]
        if h["sample_rate"] <= 0:
            raise GlfError(f"frame {i}: invalid sample_rate {h['sample_rate']}")
        try:
            img = np.frombuffer(zlib.decompress(self._d[at:at + size]), np.uint8).reshape(n, nb)
        except (zlib.error, ValueError) as e:
            raise GlfError(f"frame {i}: corrupt image payload ({e})") from None
        angles = np.frombuffer(self._d, "<f8", nb, at + size)           # rad, beam 0 first, decreasing
        c = h["sound_speed"]
        ranges = (h["range_start"] + np.arange(n)) * c / (2 * h["sample_rate"])
        ts = struct.unpack_from("<d", self._d, o + 6)[0]
        return Frame(number=i, timestamp=ts, intensity=img[:, ::-1].copy(), ranges=ranges,
                     beam_angles=angles[::-1].copy(), sound_speed=float(c))

    def close(self):
        self._d = b""
        self.n_frames = 0
