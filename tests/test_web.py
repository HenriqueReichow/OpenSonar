"""Tests the web page of the service (opensonar web) against the emulator."""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from urllib.request import Request, urlopen

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, os.path.join(ROOT, "tools"))
try:
    import zmq  # noqa: F401
    from opensonar.server import Server
    from opensonar.web import handler
except ImportError:
    zmq = None

FILE = os.path.join(ROOT, "samples", "exp1.son")


@unittest.skipUnless(zmq is not None, "no pyzmq")
@unittest.skipUnless(os.path.exists(FILE), "no samples/exp1.son")
class TestWeb(unittest.TestCase):
    def setUp(self):
        from sonar_emulator import Emulator
        self.emu = Emulator(FILE, compress_signal=True)
        self.emu.quiet = True
        threading.Thread(target=self.emu.serve_tcp, args=(0,), daemon=True).start()
        while self.emu.tcp_port is None:
            time.sleep(0.01)
        self.srv = Server("127.0.0.1", 0, 0)
        self.stop = threading.Event()
        threading.Thread(target=self.srv.serve, args=(self.stop,), daemon=True).start()
        self.dir = tempfile.TemporaryDirectory()
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), handler(f"tcp://127.0.0.1:{self.srv.rep_port}", self.dir.name))
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.http.server_port}/"

    def tearDown(self):
        self.http.shutdown()
        self.stop.set()
        time.sleep(0.3)
        self.dir.cleanup()

    def get(self, path):
        with urlopen(self.url + path) as r:
            return r.read()

    def post(self, cmd, **args):
        with urlopen(Request(self.url + "api/" + cmd, json.dumps(args).encode(), method="POST")) as r:
            return json.loads(r.read())

    def test_record_and_download(self):
        self.assertIn(b"OPENSONAR", self.get(""))
        self.assertEqual(json.loads(self.get("register_service"))["name"], "opensonar")
        self.assertEqual(len(self.post("connect", source=f"127.0.0.1:{self.emu.tcp_port}")["heads"]), 1)
        self.assertTrue(self.post("record", path="../../escape")["ok"])     # always lands in the data folder
        self.assertTrue(self.post("start", heads=[0])["ok"])
        time.sleep(1.5)
        rec = self.post("stop_record")
        self.assertGreater(rec["pings"], 0)
        self.assertEqual(rec["path"], os.path.join(self.dir.name, "escape.son"))
        files = json.loads(self.get("files"))
        self.assertEqual(files[0]["name"], "escape.son")
        self.assertEqual(len(self.get("files/escape.son")), os.path.getsize(rec["path"]))
        self.assertFalse(self.post("range", head=9, stop=5)["ok"])

    def test_live_mjpeg_stream_from_raw_pings(self):
        import io
        from PIL import Image
        self.post("connect", source=f"127.0.0.1:{self.emu.tcp_port}")
        self.assertTrue(self.post("start", heads=[0])["ok"])        # raw pings only: the page draws
        self.assertFalse(self.srv.with_image)
        with urlopen(self.url + "stream.mjpg?head=0&fps=20&width=400", timeout=20) as r:
            self.assertIn("multipart/x-mixed-replace", r.headers["Content-Type"])
            frames, t0 = [], time.time()
            while len(frames) < 3:
                line = r.readline()
                if line.lower().startswith(b"content-length:"):
                    n = int(line.split(b":")[1])
                    r.readline()
                    frames.append(r.read(n))
        pic = Image.open(io.BytesIO(frames[-1]))
        self.assertEqual((pic.format, pic.width), ("JPEG", 400))
        self.assertGreater(len(set(pic.convert("L").getdata())), 10)  # an actual fan, not a blank frame
        self.assertLess(time.time() - t0, 10)
        self.assertIn(b"stream.mjpg", self.get(""))
        self.post("stop")
