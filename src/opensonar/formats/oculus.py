""".oculus recordings (docs/OCULUS_FORMAT.md): an SQLite database whose `data` rows each hold one
ping message, zlib-compressed (u32 size + stream) or stored as is. The ping message carries the
beamformed image (u8, ranges × beams), its range step and a table of beam bearings.

Checked: log version 2, ping messages 0x23 version 2, 8-bit images without per-row gain, against
real recordings. Other messages are refused, and so are 16-bit images with gain rows.
"""
from pathlib import Path
import sqlite3
import struct
import threading
import zlib

import numpy as np

from ..frame import Frame
from ..son import OpenSonarError

MESSAGE_ID = 0x4F53                 # "SO"
PING_MESSAGE, PING_VERSION = 0x23, 2
FIRE_SIZE = 89                      # message header (16) + fire settings of a version-2 ping
# ping result fields after the fire settings: offset → (name, format)
PING_FIELDS = {
    0: ("ping_id", "I"), 4: ("status", "I"), 8: ("frequency", "d"), 16: ("temperature", "d"),
    24: ("pressure", "d"), 32: ("heading", "d"), 40: ("pitch", "d"), 48: ("roll", "d"),
    56: ("sound_speed", "d"), 64: ("ping_start", "d"), 72: ("data_size", "B"), 73: ("range_res", "d"),
    81: ("n_ranges", "H"), 83: ("n_beams", "H"), 101: ("image_offset", "I"), 105: ("image_size", "I"),
    109: ("message_size", "I"),
}
BEARINGS = FIRE_SIZE + 113          # i16 bearings in 0.01°, one per beam


class OculusError(OpenSonarError):
    pass


def unpack(payload):
    """The ping message of a `data` row: stored as is, or u32 size + zlib stream."""
    if payload[:2] == b"SO":
        return bytes(payload)
    try:
        return zlib.decompress(memoryview(payload)[4:])
    except zlib.error as e:
        raise OculusError(f"payload is neither a message nor zlib data: {e}") from None


def parse(msg):
    """(fields, beam angles in rad, image as (ranges, beams) u8) of a ping message."""
    if len(msg) < BEARINGS:
        raise OculusError(f"truncated ping message ({len(msg)} bytes)")
    oid, _, _, mid, ver = struct.unpack_from("<5H", msg, 0)
    if oid != MESSAGE_ID or (mid, ver) != (PING_MESSAGE, PING_VERSION):
        raise OculusError(f"message {mid:#x} version {ver} is not a version-2 ping")
    h = {name: struct.unpack_from("<" + fmt, msg, FIRE_SIZE + off)[0] for off, (name, fmt) in PING_FIELDS.items()}
    nr, nb = h["n_ranges"], h["n_beams"]
    if h["data_size"] != 0 or h["image_size"] != nr * nb:
        raise OculusError(f"image of {h['image_size']} bytes, data size {h['data_size']}: only 8-bit images "
                          "without gain rows are read")
    if BEARINGS + 2 * nb > len(msg) or h["image_offset"] + nr * nb > len(msg):
        raise OculusError("truncated bearings or image payload")
    angles = np.deg2rad(np.frombuffer(msg, "<i2", nb, BEARINGS) / 100.0)
    img = np.frombuffer(msg, np.uint8, nr * nb, h["image_offset"]).reshape(nr, nb)
    return h, angles, img


class OculusFile:
    """Read-only .oculus recording; frames are read on demand."""

    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()
        self._db = None
        try:
            uri = f"{Path(path).resolve().as_uri()}?mode=ro"
            # read-only, and the service reads it from its acquisition thread
            self._db = sqlite3.connect(uri, uri=True, check_same_thread=False)
            self._ids = [r[0] for r in self._db.execute("SELECT entryId FROM data ORDER BY entryId")]
            src = self._db.execute("SELECT dataSourceId, dataSourceName FROM dataSources").fetchone()
            props = dict(self._db.execute("SELECT key, value FROM dataSourceProperties WHERE dataSourceId=?",
                                          (src[0],)))
            self.model = src[1]
            try:
                self.serial = int(props.get("serialNumber") or 0)
            except (ValueError, TypeError):
                self.serial = 0
            self.n_frames = len(self._ids)
            self.first = self.frame(0) if self.n_frames else None
        except (sqlite3.DatabaseError, TypeError, OculusError) as e:
            if self._db is not None:
                self._db.close()
                self._db = None
            if isinstance(e, OculusError):
                raise
            raise OculusError(f"{path}: not a .oculus file ({e})") from None

    def frame(self, i):
        """Frame i as an opensonar.frame.Frame."""
        if not 0 <= i < self.n_frames:
            raise OculusError(f"frame {i} out of range 0..{self.n_frames - 1}")
        with self._lock:
            row = self._db.execute("SELECT timestamp, payload FROM data WHERE entryId=?",
                                   (self._ids[i],)).fetchone()
        if row is None:
            raise OculusError(f"frame {i} missing in database")
        ts, payload = row
        h, angles, img = parse(unpack(payload))
        ranges = np.arange(h["n_ranges"]) * h["range_res"]
        return Frame(number=i, timestamp=ts / 1000.0, intensity=img.copy(), ranges=ranges,
                     beam_angles=angles, sound_speed=h["sound_speed"])

    def close(self):
        with self._lock:
            if self._db is not None:
                self._db.close()
                self._db = None


class OculusWriter:
    """Writes frames that came from a live .oculus sonar (they carry their ping message) to a .oculus file
    that OculusFile reads: the tables above, one zlib-compressed ping message per `data` row."""

    def __init__(self, path, model="Oculus", serial=0):
        self.path, self.count = path, 0
        if Path(path).exists():
            Path(path).unlink()
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.executescript(
            "CREATE TABLE dataSources(dataSourceId INTEGER PRIMARY KEY, dataSourceType INT, dataSourceName TEXT);"
            "CREATE TABLE dataSourceProperties(dataSourceId INT, key TEXT, value);"
            "CREATE TABLE data(entryId INTEGER PRIMARY KEY, timestamp INT, type INT, dataSourceId INT,"
            " length INT, payload BLOB);"
            "CREATE TABLE metadata(key TEXT, value);")
        self._db.execute("INSERT INTO dataSources VALUES (1, 0, ?)", (str(model),))
        self._db.execute("INSERT INTO dataSourceProperties VALUES (1, 'serialNumber', ?)", (str(serial),))
        self._db.execute("INSERT INTO metadata VALUES ('logVersion', 2)")
        self._db.commit()

    def add(self, frame, head=0):
        if frame.raw_header is None or frame.raw_header[:2] != b"SO":
            raise OculusError("only frames from a live .oculus sonar can be written")
        msg = bytes(frame.raw_header)
        payload = struct.pack("<I", len(msg)) + zlib.compress(msg, 1)
        self._db.execute("INSERT INTO data VALUES (?, ?, 1, 1, ?, ?)",
                         (self.count + 1, int(round(frame.timestamp * 1000)), len(payload), payload))
        self.count += 1
        if self.count % 50 == 0:
            self._db.commit()

    def close(self):
        if self._db is not None:
            self._db.commit()
            self._db.close()
            self._db = None
