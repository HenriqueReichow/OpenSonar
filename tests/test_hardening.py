"""Fixes of the performance and hardening review (PR #1): vectorised delta codec, cached XY lookup, bounded
ping queues, client recovery, web page input checks, malformed .glf/.ddf files and ROS 2 stamps."""
import json
import os
import struct
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from http.server import ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import numpy as np

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, os.path.join(ROOT, "tests"))
from opensonar import frame, net  # noqa: E402
from opensonar.formats import ddf, glf  # noqa: E402

try:
    import zmq
except ImportError:
    zmq = None

FILE = os.path.join(ROOT, "samples", "exp1.son")


def decompress_reference(words, n):
    """The per-word decoder of 4.2.2, kept here as the reference of the vectorised one."""
    w = np.asarray(words, np.uint16)
    out = np.empty(3 * len(w) + 1, np.uint16)
    k, mode, base = 0, 0, 0
    for v in w.tolist():
        if not v & 0x8000:
            m = (v >> 12) & 7
            if m == 4 or m == 6:
                mode, base = (5 if m == 4 else 7), (v & 0x1FFF) * 2
            else:
                out[k] = v
                k += 1
        elif mode == 5:
            out[k:k + 3] = (base + (v & 31), base + (v >> 5 & 31), base + (v >> 10 & 31))
            k += 3
        elif mode == 7:
            out[k:k + 2] = (base + (v & 0x7F), base + (v >> 8 & 0x7F))
            k += 2
        else:
            raise net.NetError(f"delta word {v:#06x} without a mode")
    s = out[:min(k, n)]
    return s if k >= n else np.concatenate([s, np.full(n - k, 0x800, np.uint16)])


def to_xy_reference(f, res):
    """The XY lookup of 4.2.2 (no cache)."""
    r, th = f.ranges, f.beam_angles
    r_max = r[-1]
    x_lo, x_hi = r_max * min(np.sin(th[0]), 0.0), r_max * max(np.sin(th[-1]), 0.0)
    cols = int(np.ceil((x_hi - x_lo) / res)) + 1
    rows = int(np.ceil(r_max / res)) + 1
    X = x_lo + res * np.arange(cols)[None, :]
    Y = r_max - res * np.arange(rows)[:, None]
    ri = np.rint(np.interp(np.hypot(X, Y), r, np.arange(len(r)), left=-1, right=-1)).astype(int)
    ti = np.rint(np.interp(np.arctan2(X, Y), th, np.arange(len(th)), left=-1, right=-1)).astype(int)
    inside = (ri >= 0) & (ti >= 0)
    out = np.zeros((rows, cols), np.uint16)
    out[inside] = f.intensity[ri[inside], ti[inside]]
    return out


class TestCodec(unittest.TestCase):
    def test_vectorised_decoder_matches_the_reference(self):
        rng = np.random.default_rng(1)
        for _ in range(30):
            smooth = np.cumsum(rng.integers(-20, 21, rng.integers(1, 3000))) % 0x1000
            noisy = rng.integers(0, 0x1000, rng.integers(1, 500))
            for samples in (smooth.astype(np.uint16), noisy.astype(np.uint16)):
                words = net.compress(samples)
                for n in (len(samples), len(samples) - 1, len(samples) + 7):
                    np.testing.assert_array_equal(net.decompress(words, max(n, 0)),
                                                  decompress_reference(words, max(n, 0)))

    def test_word_without_a_mode_is_an_error(self):
        with self.assertRaises(net.NetError):
            net.decompress(np.array([0x8001], np.uint16), 3)


class TestXY(unittest.TestCase):
    def test_cached_lookup_is_identical_to_the_reference(self):
        rng = np.random.default_rng(2)
        for nb, ns, half in ((48, 2000, 14.0), (96, 512, 15.0), (256, 700, 65.0), (512, 400, 65.0)):
            th = np.deg2rad(np.linspace(-half, half, nb))
            r = np.linspace(0.7, 0.7 + ns * 0.01, ns)
            f = frame.Frame(0, 0.0, rng.integers(0, 65535, (ns, nb), dtype=np.uint16), r, th, 1500.0)
            for _ in range(2):                                   # second call comes from the cache
                img, _ = frame.to_xy(f)
                np.testing.assert_array_equal(img, to_xy_reference(f, float(f.res)))


@unittest.skipUnless(zmq is not None, "no pyzmq")
class TestQueuesAndClient(unittest.TestCase):
    def test_client_recovers_after_a_service_that_did_not_reply(self):
        from opensonar.client import Client, ServerError
        ctx = zmq.Context.instance()
        rep = ctx.socket(zmq.REP)
        port = rep.bind_to_random_port("tcp://127.0.0.1")
        c = Client(f"tcp://127.0.0.1:{port}", timeout=0.3)
        with self.assertRaises(ServerError):
            c.call("status")                                     # the service reads it but never answers
        rep.recv()
        rep.send(b"{}")                                          # late reply to the closed socket: dropped
        got = threading.Event()

        def answer():
            rep.recv()
            rep.send(b'{"ok": true, "version": 1}')
            got.set()
        threading.Thread(target=answer, daemon=True).start()
        c.timeout = 5.0
        self.assertEqual(c.call("status")["version"], 1)        # the same client works again
        self.assertTrue(got.wait(5))
        c.close()
        rep.close(0)

    @unittest.skipUnless(os.path.exists(FILE), "no samples/exp1.son")
    def test_a_slow_subscriber_gets_recent_pings_not_a_backlog(self):
        from opensonar.client import Client, Subscriber
        from opensonar.server import Server
        srv = Server("127.0.0.1", 0, 0)
        stop = threading.Event()
        threading.Thread(target=srv.serve, args=(stop,), daemon=True).start()
        try:
            c = Client(f"tcp://127.0.0.1:{srv.rep_port}", timeout=30)
            c.connect(FILE)
            sub = Subscriber(f"tcp://127.0.0.1:{srv.pub_port}")
            time.sleep(0.3)
            c.start([0], image=False, speed=4.0)                 # ~75 pings/s, the file lasts ~10 s
            time.sleep(6)                                        # the subscriber does not read meanwhile
            published = c.status()["published"]
            waiting = 0
            while (seq := sub.recv(timeout=5).meta["seq"]) < published:   # what was held for it
                waiting += 1
            self.assertGreater(published, 300)
            self.assertLess(waiting, published / 3)             # bounded queues, not every ping since start
            c.stop()
            sub.close()
            c.close()
        finally:
            stop.set()


@unittest.skipUnless(zmq is not None, "no pyzmq")
class TestWebInput(unittest.TestCase):
    def setUp(self):
        from opensonar.web import handler
        self.dir = tempfile.TemporaryDirectory()
        self.data = os.path.join(self.dir.name, "data")
        os.mkdir(self.data)
        with open(os.path.join(self.data, "ok.son"), "wb") as f:
            f.write(b"x" * 10)
        with open(os.path.join(self.dir.name, "secret.son"), "wb") as f:
            f.write(b"secret")
        with open(os.path.join(self.data, "notes.txt"), "w") as f:
            f.write("not a recording")
        os.symlink(os.path.join(self.dir.name, "secret.son"), os.path.join(self.data, "link.son"))
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), handler("tcp://127.0.0.1:1", self.data))
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.http.server_port}/"

    def tearDown(self):
        self.http.shutdown()
        self.http.server_close()
        self.dir.cleanup()

    def status(self, path, data=None, headers=None):
        try:
            with urlopen(Request(self.url + path, data, headers or {}, method="POST" if data is not None else "GET")) as r:
                return r.status, r.headers, r.read()
        except HTTPError as e:
            return e.code, e.headers, e.read()

    def test_downloads_stay_in_the_data_folder(self):
        code, headers, body = self.status("files/ok.son")
        self.assertEqual((code, body), (200, b"x" * 10))
        self.assertIn('filename="ok.son"', headers["Content-Disposition"])
        for path in ("files/link.son", "files/%2e%2e%2fsecret.son", "files/..%5csecret.son", "files/notes.txt",
                     "files/ok.son%0d%0aX-Injected:%201"):
            code, headers, body = self.status(path)
            self.assertEqual(code, 404, path)
            self.assertNotIn(b"secret", body)
            self.assertIsNone(headers.get("X-Injected"))
        names = [x["name"] for x in json.loads(self.status("files")[2])]
        self.assertNotIn("notes.txt", names)

    def test_post_checks(self):
        code, _, _ = self.status("api/status", b"{}", {"Origin": "http://evil.example", "Host": "127.0.0.1"})
        self.assertEqual(code, 403)
        code, _, _ = self.status("api/status", b"x" * 70000)
        self.assertEqual(code, 413)
        code, _, _ = self.status("api/status", b"[1, 2]")
        self.assertEqual(code, 400)
        code, _, _ = self.status("api/status", b"not json")
        self.assertEqual(code, 400)


class TestMalformedFiles(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.dir.cleanup()

    def test_truncated_or_invalid_glf_records_fail_fast(self):
        from test_oculus_glf import glf_image
        img = np.zeros((10, 4), np.uint8)
        good = glf_image(img, np.deg2rad(np.linspace(10, -10, 4)), 1.0)
        bad_bounds = bytearray(good)
        struct.pack_into("<I", bad_bounds, 31, 0)               # range end before range start
        for data in (good[:30], good[:60], bytes(bad_bounds)):
            path = os.path.join(self.dir.name, f"t{len(data)}.glf")
            with zipfile.ZipFile(path, "w") as z:
                z.writestr("data_t.dat", data)
            t = time.time()
            with self.assertRaises(glf.GlfError):
                glf.GlfFile(path)
            self.assertLess(time.time() - t, 5)

    def test_ddf_with_zero_dimensions_is_rejected(self):
        path = os.path.join(self.dir.name, "z.ddf")
        with open(path, "wb") as f:
            f.write(b"DDF\x03" + bytes(2000))
        with self.assertRaises(ddf.DdfError):
            ddf.DdfFile(path)


class TestRosStamp(unittest.TestCase):
    def test_nanoseconds_never_reach_one_second(self):
        try:
            sys.path.insert(0, os.path.join(ROOT, "ros2", "opensonar_ros"))
            from opensonar_ros.sonar_node import stamp_of
            stamp_of(0.0)
        except ImportError:
            self.skipTest("ROS 2 is not sourced")
        for t in (1718205659.9999999999, 41.99999999996, 10.0, 0.5):
            s = stamp_of(t)
            self.assertLess(s.nanosec, 1_000_000_000)
            self.assertAlmostEqual(s.sec + s.nanosec / 1e9, t, places=6)


if __name__ == "__main__":
    unittest.main()
