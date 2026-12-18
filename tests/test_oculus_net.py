"""Live .oculus driver against the emulator (tools/oculus_emulator.py): frames, settings, reconnection,
recording through the service and discovery."""
import os
import socket
import sys
import tempfile
import threading
import time
import unittest

import numpy as np

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import opensonar  # noqa: E402
from opensonar import oculus_net  # noqa: E402
from opensonar.sdk import ApiError, NoPing  # noqa: E402


def wait_for(cond, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


class TestMessages(unittest.TestCase):
    def test_fire_message_round_trip(self):
        s = dict(mode="low", ping_rate="high", range=12.5, gain=60.0, sound_speed=0.0, salinity=35.0, gamma=127)
        msg = oculus_net.fire_message(s)
        self.assertEqual(len(msg), 89)
        self.assertEqual(msg[:2], b"SO")
        got = oculus_net.read_fire(msg)
        self.assertEqual({k: got[k] for k in s}, s)
        self.assertEqual(got["flags"], 0x09)                    # range in metres, simple 8-bit pings

    def test_status_message(self):
        st = oculus_net.read_status(oculus_net.status_message(77, 1032, "10.0.0.5", "10.0.0.9", 23.0))
        self.assertEqual((st["serial"], st["model"], st["ip"], st["connected_ip"], st["temperature"]),
                         (77, "M750d", "10.0.0.5", "10.0.0.9", 23.0))
        with self.assertRaises(oculus_net.OculusNetError):
            oculus_net.read_status(b"SO" + bytes(20))


class TestLive(unittest.TestCase):
    def setUp(self):
        from oculus_emulator import Emulator
        self.emu = Emulator()
        threading.Thread(target=self.emu.serve_tcp, args=(0, "127.0.0.1"), daemon=True).start()
        while self.emu.tcp_port is None:
            time.sleep(0.01)

    def tearDown(self):
        self.emu.stop()

    def open(self, **kw):
        return opensonar.open(f"127.0.0.1:{self.emu.tcp_port}", family="oculus", discovery_timeout=0, **kw)

    def test_frames_and_settings(self):
        with self.open(range=8.0) as s:
            h = s.heads[0]
            self.assertEqual(s.sonar_type, "oculus")
            f = h.ping(timeout=3)
            self.assertEqual(f.intensity.shape, (400, 256))
            self.assertEqual(f.intensity[205, 120], 220)
            self.assertAlmostEqual(f.ranges[-1] + (f.ranges[1] - f.ranges[0]), 8.0, places=6)
            self.assertAlmostEqual(np.rad2deg(f.beam_angles[0]), -65.0, places=1)
            h.adjust_range(0, 20)
            h.adjust_gain(80)
            h.adjust_fluid_type("saltwater")
            h.adjust_frequency("low")
            self.assertTrue(wait_for(lambda: self.emu.settings["mode"] == "low"))
            st = self.emu.settings
            self.assertEqual((st["range"], st["gain"], st["salinity"]), (20.0, 80.0, 35.0))
            s.drop_queued()
            self.assertTrue(wait_for(lambda: abs(h.ping(timeout=3).ranges[-1] - 20.0) < 0.1))
            with self.assertRaises(ApiError):
                h.adjust_frequency("medium")
            with self.assertRaises(ApiError):
                h.adjust_sound_speed(900)
            with self.assertRaises(ApiError):
                h.adjust_tvg(3)
            image, _ = h.image(f)
            self.assertGreater(image.size, 0)

    def test_reconnects_and_sends_the_settings_again(self):
        with self.open() as s:
            h = s.heads[0]
            h.ping(timeout=3)
            h.adjust_range(0, 15)
            self.assertTrue(wait_for(lambda: self.emu.settings["range"] == 15.0))
            n = len(self.emu.fires)
            self.emu.drop()
            self.assertTrue(wait_for(lambda: s.link_status()["reconnects"] == 1, 10))
            self.assertIn("reconnected", s.warning)
            self.assertGreater(len(self.emu.fires), n)
            self.assertEqual(self.emu.settings["range"], 15.0)  # the settings were sent again
            s.drop_queued()
            self.assertIsNotNone(h.ping(timeout=3))

    def test_no_ping_while_standby(self):
        with self.open() as s:
            h = s.heads[0]
            h.adjust_ping_rate("standby")
            time.sleep(0.3)
            s.drop_queued()
            with self.assertRaises(NoPing):
                h.ping(timeout=0.5)
            time.sleep(oculus_net.DATA_TIMEOUT + 0.5)           # silence is not a lost connection in standby
            self.assertEqual(s.link_status()["reconnects"], 0)

    def test_service_records_a_oculus_file(self):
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
                c.connect(f"127.0.0.1:{self.emu.tcp_port}", family="oculus", discovery_timeout=0)
                c.record(os.path.join(d, "r"))
                c.start([0])
                self.assertTrue(wait_for(lambda: c.status()["recorded"] >= 5, 10))
                self.emu.drop()                                  # recording goes on across a reconnection
                self.assertTrue(wait_for(lambda: (c.status().get("link") or {}).get("reconnects") == 1, 10))
                before = c.status()["recorded"]
                self.assertTrue(wait_for(lambda: c.status()["recorded"] >= before + 5, 10))
                rec = c.stop_record()
                c.stop()
                self.assertTrue(rec["path"].endswith(".oculus"))
                with opensonar.open(rec["path"]) as f:
                    self.assertEqual(f.heads[0].n_pings, rec["pings"])
                    self.assertEqual(f.heads[0].ping(0).intensity[205, 120], 220)
        finally:
            stop.set()


class TestDiscovery(unittest.TestCase):
    def test_status_broadcast_is_heard(self):
        from oculus_emulator import Emulator
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()
        emu = Emulator(serial=555, part_number=1042)
        threading.Thread(target=emu.serve_status, args=("127.0.0.1", port, 0.2), daemon=True).start()
        try:
            found = oculus_net.discover(1.0, port)
        finally:
            emu.stop()
        self.assertEqual([(f["serial"], f["model"], f["busy"]) for f in found], [(555, "M1200d", False)])


if __name__ == "__main__":
    unittest.main()
