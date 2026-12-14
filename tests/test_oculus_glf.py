""".oculus and .glf readers: synthetic files built here, plus samples/oculus/*.oculus and samples/glf/*.glf
when present."""
import glob
import os
import sqlite3
import struct
import sys
import tempfile
import unittest
import zipfile
import zlib

import numpy as np

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "src"))
import opensonar  # noqa: E402
from opensonar.formats import glf, oculus  # noqa: E402

SAMPLES = sorted(glob.glob(os.path.join(ROOT, "samples", "oculus", "*.oculus"))
                 + glob.glob(os.path.join(ROOT, "samples", "glf", "*.glf")))


def oculus_message(img, bearings, range_res=0.005, sound_speed=1485.0):
    """Version-2 ping message: 8-bit image (ranges, beams), bearings in degrees."""
    nr, nb = img.shape
    offset = oculus.BEARINGS + 2 * nb
    msg = bytearray(offset + nr * nb)
    struct.pack_into("<5HI", msg, 0, oculus.MESSAGE_ID, 1, 0, oculus.PING_MESSAGE, oculus.PING_VERSION, len(msg) - 16)
    values = dict(sound_speed=sound_speed, range_res=range_res, n_ranges=nr, n_beams=nb, image_offset=offset,
                  image_size=nr * nb, message_size=len(msg))
    for off, (name, fmt) in oculus.PING_FIELDS.items():
        struct.pack_into("<" + fmt, msg, oculus.FIRE_SIZE + off, values.get(name, 0))
    struct.pack_into(f"<{nb}h", msg, oculus.BEARINGS, *np.rint(np.asarray(bearings) * 100).astype(int))
    msg[offset:] = img.tobytes()
    return bytes(msg)


def write_oculus(path, frames, bearings, t0_ms=1718205659889, compress=True):
    db = sqlite3.connect(path)
    db.executescript("""CREATE TABLE dataSources(dataSourceId INTEGER PRIMARY KEY, dataSourceType INT,
                        dataSourceName TEXT); CREATE TABLE dataSourceProperties(dataSourceId INT, key TEXT, value);
                        CREATE TABLE data(entryId INTEGER PRIMARY KEY, timestamp INT, type INT, dataSourceId INT,
                        length INT, payload BLOB);""")
    db.execute("INSERT INTO dataSources VALUES (1, 0, 'test head')")
    db.execute("INSERT INTO dataSourceProperties VALUES (1, 'serialNumber', 4321)")
    for i, img in enumerate(frames):
        msg = oculus_message(img, bearings)
        payload = struct.pack("<I", len(msg)) + zlib.compress(msg) if compress else msg
        db.execute("INSERT INTO data VALUES (?, ?, 1, 1, ?, ?)", (i + 1, t0_ms + 100 * i, len(payload), payload))
    db.commit()
    db.close()


def glf_image(img, bearings_rad, t, version=2, sample_rate=301408, sound_speed=1489.0):
    """Image record: img is (ranges, beams) with beam 0 first, as in the file."""
    nr, nb = img.shape
    data = zlib.compress(img.tobytes())
    head = struct.pack("<BBIdBHHH", 0x2A, 1, 0, t, glf.IMAGE, 1524, 100, 0)
    head += struct.pack(glf.IMAGE_FIELDS, 1, 0xEFEF, version, 0, nr, 1, 0, nb)
    head += b"\0\0" if version == 3 else b""
    tail = glf.TAIL.pack(12, sample_rate, 120.0, t, 0, sound_speed, 62, 0, 2, 4, 0, 0xDEDE)
    return head + struct.pack("<I", len(data)) + data + np.asarray(bearings_rad, "<f8").tobytes() + tail


def write_glf(path, frames, bearings_rad, version=2, t0=1402657033.25):
    status = struct.pack("<BBIdBHHH", 0x2A, 1, 0, t0, 3, 1524, 100, 0) + bytes(218)
    log = b"".join(glf_image(img, bearings_rad, t0 + i, version) + status for i, img in enumerate(frames))
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("t.cfg", "<genesisLog/>")
        z.writestr("data_t.dat", log + b"\xde\xde")


class TestOculus(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        rng = np.random.default_rng(5)
        self.data = [rng.integers(0, 256, (40, 16), dtype=np.uint8) for _ in range(3)]
        self.bearings = np.linspace(-30, 30, 16)

    def tearDown(self):
        self.dir.cleanup()

    def test_frames_ranges_time(self):
        for compress in (True, False):
            path = os.path.join(self.dir.name, f"t{compress}.oculus")
            write_oculus(path, self.data, self.bearings, compress=compress)
            with opensonar.open(path) as s:
                h = s.heads[0]
                self.assertEqual((s.sonar_type, s.serial, h.model, h.n_pings), ("oculus", 4321, "test head", 3))
                f = h.ping(2)
            np.testing.assert_array_equal(f.intensity, self.data[2])
            np.testing.assert_allclose(np.rad2deg(f.beam_angles), np.rint(self.bearings * 100) / 100)
            self.assertAlmostEqual(f.ranges[-1], 39 * 0.005)
            self.assertAlmostEqual(f.timestamp, 1718205660.089)
            self.assertEqual(f.sound_speed, 1485.0)

    def test_read_from_another_thread(self):
        """The service opens the file in one thread and reads the pings in its acquisition thread."""
        import threading
        path = os.path.join(self.dir.name, "t.oculus")
        write_oculus(path, self.data, self.bearings)
        with opensonar.open(path) as s:
            out = []
            t = threading.Thread(target=lambda: out.append(s.heads[0].ping(1).intensity))
            t.start()
            t.join()
            np.testing.assert_array_equal(out[0], self.data[1])

    def test_not_a_ping(self):
        msg = bytearray(oculus_message(self.data[0], self.bearings))
        struct.pack_into("<H", msg, 6, 0x22)
        with self.assertRaises(oculus.OculusError):
            oculus.parse(bytes(msg))

    def test_not_sqlite(self):
        path = os.path.join(self.dir.name, "x.oculus")
        with open(path, "wb") as f:
            f.write(b"not a database" * 100)
        with self.assertRaises(oculus.OculusError):
            opensonar.open(path)


class TestGlf(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        rng = np.random.default_rng(6)
        self.data = [rng.integers(0, 256, (50, 8), dtype=np.uint8) for _ in range(3)]
        self.bearings = np.deg2rad(np.linspace(32.5, -32.5, 8))       # beam 0 first, decreasing

    def tearDown(self):
        self.dir.cleanup()

    def test_frames_ranges_time(self):
        for version in (2, 3):
            path = os.path.join(self.dir.name, f"t{version}.glf")
            write_glf(path, self.data, self.bearings, version)
            with opensonar.open(path) as s:
                h = s.heads[0]
                self.assertEqual((s.sonar_type, s.serial, h.n_pings), ("glf", 1524, 3))
                f = h.ping(1)
            np.testing.assert_array_equal(f.intensity, self.data[1][:, ::-1])
            np.testing.assert_allclose(f.beam_angles, self.bearings[::-1])
            self.assertAlmostEqual(f.ranges[1] - f.ranges[0], 1489 / (2 * 301408))
            self.assertAlmostEqual(f.timestamp, 1402657034.25)

    def test_no_images(self):
        path = os.path.join(self.dir.name, "s.glf")
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("data_s.dat", struct.pack("<BBIdBHHH", 0x2A, 1, 0, 1.0, 3, 1524, 100, 0) + bytes(218))
        with self.assertRaises(glf.GlfError):
            opensonar.open(path)

    def test_not_zip(self):
        path = os.path.join(self.dir.name, "x.glf")
        with open(path, "wb") as f:
            f.write(b"junk")
        with self.assertRaises(glf.GlfError):
            opensonar.open(path)


@unittest.skipUnless(SAMPLES, "no samples/oculus/*.oculus or samples/glf/*.glf")
class TestRecordings(unittest.TestCase):
    def test_every_frame_reads(self):
        for path in SAMPLES:
            with opensonar.open(path) as s:
                h = s.heads[0]
                frames = list(h.pings())
                img, _ = h.image(frames[0], "xy")
            self.assertEqual(len(frames), h.n_pings)
            stamps = [f.timestamp for f in frames]
            self.assertTrue(all(b >= a for a, b in zip(stamps, stamps[1:])))
            self.assertTrue(np.all(np.diff(frames[0].beam_angles) > 0))
            self.assertGreater(img.max(), 0)


if __name__ == "__main__":
    unittest.main()
