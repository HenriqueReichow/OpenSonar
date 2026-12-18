"""Live P900/M900 connection that drops (cable, power, the sonar rebooting): the SDK reconnects by itself,
applies the settings again, and the service keeps acquiring and recording."""
import os
import socket
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import opensonar  # noqa: E402
from opensonar.sdk import NoPing  # noqa: E402

FILE = os.path.join(ROOT, "samples", "exp1.son")


class Cable:
    """TCP proxy between the driver and the emulator that can be cut (`unplug`) and restored (`plug`)."""

    def __init__(self, target_port):
        self.target = ("127.0.0.1", target_port)
        self.up = threading.Event()
        self.up.set()
        self.links = []
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(4)
        self.port = self.srv.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                a, _ = self.srv.accept()
            except OSError:
                return
            if not self.up.is_set():
                a.close()                                       # nothing at the other end
                continue
            b = socket.create_connection(self.target)
            self.links += [a, b]
            for x, y in ((a, b), (b, a)):
                threading.Thread(target=self._pipe, args=(x, y), daemon=True).start()

    @staticmethod
    def _pipe(x, y):
        try:
            while d := x.recv(65536):
                y.sendall(d)
        except OSError:
            pass
        for s in (x, y):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def unplug(self):
        self.up.clear()
        for s in self.links:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        self.links = []

    def plug(self):
        self.up.set()

    def close(self):
        self.unplug()
        self.srv.close()


@unittest.skipUnless(os.path.exists(FILE), "no samples/exp1.son")
class TestReconnect(unittest.TestCase):
    def setUp(self):
        from sonar_emulator import Emulator
        self.emu = Emulator(FILE, compress_signal=True)
        self.emu.quiet = True
        threading.Thread(target=self.emu.serve_tcp, args=(0,), daemon=True).start()
        while self.emu.tcp_port is None:
            time.sleep(0.01)
        self.cable = Cable(self.emu.tcp_port)

    def tearDown(self):
        self.cable.close()

    def _next_ping(self, head, timeout=20):
        end = time.time() + timeout
        while time.time() < end:
            try:
                return head.ping()
            except NoPing:
                continue
        self.fail("no ping after reconnecting")

    def test_sdk_reconnects_and_applies_the_settings_again(self):
        with opensonar.open(f"127.0.0.1:{self.cable.port}") as s:
            h = s.heads[0]
            h.adjust_range(0.5, 3.0)
            time.sleep(0.3)
            self.assertAlmostEqual(self._next_ping(h).range_stop, 3.0, delta=0.06)
            self.cable.unplug()
            with self.assertRaises(NoPing):
                h.ping()
            self.assertIn("connection to the sonar lost", s.warning)
            with self.assertRaises(NoPing):                     # still down: one attempt per call
                h.ping()
            self.cable.plug()
            p = self._next_ping(h)
            self.assertAlmostEqual(p.range_stop, 3.0, delta=0.06)   # the range was sent again
            link = s.link_status()
            self.assertEqual(link["reconnects"], 1)
            self.assertIn("reconnected", link["warning"])
            self.assertFalse(link["streams"])

    def test_service_keeps_acquiring_and_recording(self):
        try:
            import zmq  # noqa: F401
        except ImportError:
            self.skipTest("no pyzmq")
        from opensonar.client import Client
        from opensonar.server import Server
        srv = Server("127.0.0.1", 0, 0)
        stop = threading.Event()
        threading.Thread(target=srv.serve, args=(stop,), daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as d, Client(f"tcp://127.0.0.1:{srv.rep_port}", timeout=30) as c:
                c.connect(f"127.0.0.1:{self.cable.port}")
                c.record(os.path.join(d, "r"))
                c.start([0])
                time.sleep(1.0)
                before = c.status()["recorded"]
                self.cable.unplug()
                time.sleep(2.5)
                st = c.status()
                self.assertIn("connection to the sonar lost", st["warning"])
                self.assertTrue(st["running"])                  # still acquiring, not stopped with an error
                self.cable.plug()
                end = time.time() + 20
                while c.status()["recorded"] <= before + 5 and time.time() < end:
                    time.sleep(0.2)
                st = c.status()
                self.assertGreater(st["recorded"], before + 5)
                self.assertIsNone(st["error"])
                self.assertIn("reconnected", st["warning"])
                rec = c.stop_record()
                c.stop()
                with opensonar.open(rec["path"]) as f:
                    self.assertEqual(f.heads[0].n_pings, rec["pings"])   # one file across the gap
        finally:
            stop.set()


if __name__ == "__main__":
    unittest.main()
