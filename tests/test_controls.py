"""Sonar controls and imaging options: status/temperature, sound speed/fluid type, ping interval,
external hardware trigger, RangeProfile, and image resolution/sizing/threshold/sound-speed overrides.

Runs entirely without local .son sample files.
"""
import importlib.util
import os
import socket
import struct
import sys
import tempfile
import threading
import unittest
import xml.etree.ElementTree as ET

import numpy as np
import pytest

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "src"))

from opensonar import frame, image, net, sdk  # noqa: E402
from opensonar.son import HeadConfig, Ping, Transducer  # noqa: E402


def _synthetic_head_and_ping():
    n_pulse = 64
    t_p = np.linspace(0, 1, n_pulse, dtype=np.float32)
    pulse = (np.cos(2 * np.pi * (4 * t_p + 6 * t_p * t_p)) + 0j).astype(np.complex64)
    norm = np.ones(128, dtype=np.float32)
    raw = {"u16_a": 4, "u32_a": 1200000, "u32_b": 24000000, "f_a": np.float32(0.00089),
           "u32_d": 600000, "u32_e": 300000, "f_g": np.float32(1.0), "u16_bcdef": [1, 256, 256, 0, 0]}
    cfg = HeadConfig("P900-130", 0.62, 100.0, 10.0, 0.25, 900000, 1540, pulse, norm, raw)
    tr = Transducer(0, 1200000, 600000, 0)
    tr.position = (0.0, 0.0, 0.0)
    tr.rotation = (0.0, 0.0, 0.0)
    tr.oriented = True
    cfg.transducers = [tr]
    # 12-bit signal with a clear tonal echo in the middle of the window
    n_sig = 12000
    k = np.arange(n_sig, dtype=np.float32)
    sig = np.full(n_sig, 2048.0, dtype=np.float32)
    sig[4000:5000] += 800.0 * np.sin(2 * np.pi * 0.25 * k[4000:5000])
    sig[8000:8600] += 1400.0 * np.sin(2 * np.pi * 0.25 * k[8000:8600])
    ping = Ping(1, 1700000000.0, 0, 1.0, 10.0, [np.clip(sig, 0, 4095).astype(np.uint16)], [], pad_to_window=False)
    return cfg, ping


def _start_mock_sonar(external_trigger=True, temperature=31.5):
    cfg, sample_ping = _synthetic_head_and_ping()
    state = {
        "sound_speed": 1540, "ping_interval": 0, "gain": 10.0, "tvg": 0.25,
        "window_start": 1.0, "window_stop": 10.0,
        "temperature": temperature, "external_trigger": external_trigger,
        "trig_enabled": False, "trig_dir": "input", "trig_delay": 0, "trig_event": 0,
        "frames": [],
    }
    p_arr = np.empty(2 * cfg.pulse.size, ">f4")
    p_arr[0::2], p_arr[1::2] = cfg.pulse.real, cfg.pulse.imag
    pulse_bytes = p_arr.tobytes()
    norm_bytes = cfg.normalization.astype(">f4").tobytes()

    def build_sonar():
        sonar = ET.Element("Sonar", Type="291", SerialNumber="2058",
                           ExternalTriggerPresent="1" if state["external_trigger"] else "0")
        ET.SubElement(sonar, "Name").text = "P900-130"
        ET.SubElement(sonar, "Revision", Firmware="6262", FPGA="0")
        h = ET.SubElement(sonar, "Head", id="0", Enabled="1", CenterFreq="900000", RxSampFreq="1200000",
                          TxSampFreq="24000000", ElementSpacing="0.00089", MaxRange="100", MinRange="0.62",
                          HeadType="4")
        ET.SubElement(h, "Name").text = "P900-130"
        ET.SubElement(h, "Settings", WindowStart=str(state["window_start"]), WindowStop=str(state["window_stop"]),
                      Gain=str(state["gain"]), TVG=str(state["tvg"]), SoundSpeed=str(state["sound_speed"]),
                      PingInterval=str(state["ping_interval"]))
        ET.SubElement(h, "Pulse", StartFreq="600000", StopFreq="300000", TBW="1.0",
                      Samples=str(cfg.pulse.size), Attachment="0")
        ET.SubElement(h, "Normalization", Len=str(cfg.normalization.size), Attachment="1")
        tr = ET.SubElement(h, "Transducer", id="0", HighFreq="1200000", LowFreq="600000", Orientation="RIGHT")
        ET.SubElement(tr, "MountingOrientation", X_Offset="0", Y_Offset="0", Z_Offset="0",
                      X_Rotation="0", Y_Rotation="0", Z_Rotation="0")
        return sonar

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    port = srv.getsockname()[1]
    stop = threading.Event()
    srv.settimeout(0.2)

    def handle_client(conn):
        buf = b""
        try:
            while not stop.is_set():
                d = conn.recv(65536)
                if not d:
                    break
                buf += d
                while len(buf) >= 4:
                    size = struct.unpack_from(">I", buf)[0]
                    if len(buf) < size:
                        break
                    msg, buf = buf[:size], buf[size:]
                    _, _, kind, ident = net.read_header(msg)
                    body = msg[14:]
                    state["frames"].append((kind, bytes(body)))
                    if kind == net.SETTINGS_REQ:
                        conn.sendall(net.xml_message(net.SETTINGS_UPDATE, build_sonar(), (pulse_bytes, norm_bytes), ident))
                    elif kind == net.SETTINGS_UPDATE:
                        root, _ = net.read_xml(body)
                        for st in root.iter("Settings"):
                            if "SoundSpeed" in st.attrib:
                                state["sound_speed"] = int(float(st.attrib["SoundSpeed"]))
                            if "PingInterval" in st.attrib:
                                state["ping_interval"] = int(float(st.attrib["PingInterval"]))
                    elif kind == net.STATUS_REQ:
                        st = ET.Element("Status")
                        if state["temperature"] is not None:
                            ET.SubElement(st, "temp", internal=f"{state['temperature']:.2f}")
                        if state["external_trigger"]:
                            hw = ET.SubElement(st, "hw_trig", enabled="1" if state["trig_enabled"] else "0")
                            if state["trig_dir"] == "output":
                                ET.SubElement(hw, "output", event=str(state["trig_event"]))
                            else:
                                ET.SubElement(hw, "input", delay=str(state["trig_delay"]))
                        conn.sendall(net.xml_message(net.STATUS_RES, st, (), ident))
                    elif kind == net.ENABLE_TRIGGER:
                        state.update(trig_enabled=True, trig_dir="input", trig_delay=body[0] if body else 0)
                    elif kind == net.DISABLE_TRIGGER:
                        state["trig_enabled"] = False
                    elif kind == net.ENABLE_TRIGGER_OUTPUT:
                        ev = struct.unpack_from(">I", body)[0] if len(body) >= 4 else 0
                        state.update(trig_enabled=True, trig_dir="output", trig_event=ev)
                    elif kind == net.PING_REQ:
                        p = ET.Element("Ping", Head="0", Number="1", Timestamp="1700000000.0",
                                       SoundSpeed=str(state["sound_speed"]), WindowStart="1.0", WindowStop="10.0")
                        d_el = ET.SubElement(p, "Data", Samples=str(sample_ping.signals[0].size))
                        ET.SubElement(d_el, "Transducer", ID="0", Attachment="0", ByteOrder="LITTLE")
                        att = sample_ping.signals[0].astype("<u2").tobytes()
                        conn.sendall(net.xml_message(net.PING_RES, p, (att,), ident))
                    elif kind == net.TIME_REQ:
                        conn.sendall(net.message(net.TIME_RES, body[:6] + body[:6], ident))
        except OSError:
            pass
        finally:
            conn.close()

    def accept_loop():
        while not stop.is_set():
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=handle_client, args=(conn,), daemon=True).start()

    threading.Thread(target=accept_loop, daemon=True).start()

    def close():
        stop.set()
        srv.close()

    return port, state, close


class TestDriver(unittest.TestCase):
    def test_status_xml_parsing(self):
        el = ET.fromstring('<Status><temp internal="34.5"/><hw_trig enabled="1"><input delay="15"/></hw_trig></Status>')
        st = net.status_from_xml(el)
        self.assertAlmostEqual(st.temperature, 34.5)
        self.assertTrue(st.trigger.enabled)
        self.assertEqual((st.trigger.direction, st.trigger.delay_ms), ("input", 15))

        el2 = ET.fromstring('<Status><hw_trig enabled="1"><output event="2"/></hw_trig></Status>')
        st2 = net.status_from_xml(el2)
        self.assertIsNone(st2.temperature)
        self.assertEqual((st2.trigger.direction, st2.trigger.output_event), ("output", 2))

        st3 = net.status_from_xml(ET.fromstring('<Status temp="21.0" />'))
        self.assertAlmostEqual(st3.temperature, 21.0)

    def test_live_status_sound_speed_interval_and_trigger(self):
        port, state, close = _start_mock_sonar(external_trigger=True, temperature=32.5)
        self.addCleanup(close)
        with sdk.open(f"127.0.0.1:{port}", sync_clock=False) as s:
            self.assertTrue(s.external_trigger_present)
            self.assertAlmostEqual(s.temperature(), 32.5)
            h = s.head(0)
            h.adjust_fluid_type("freshwater")
            self.assertEqual(h.sound_speed, 1480)
            h.adjust_fluid_type("saltwater")
            self.assertEqual(h.sound_speed, 1540)
            h.adjust_sound_speed(1505)
            self.assertEqual(h.sound_speed, 1505)
            h.adjust_ping_interval(250)
            self.assertEqual(h.ping_interval, 250)
            # Trigger input (clamped at 100 ms), output, disable
            self.assertEqual(s.enable_external_trigger(15), 15)
            st = s.sonar_status()
            self.assertTrue(st.trigger.enabled and st.trigger.direction == "input" and st.trigger.delay_ms == 15)
            self.assertEqual(s.enable_external_trigger(250), 100)
            self.assertEqual(s.enable_external_trigger_output("end_acq"), 2)
            st2 = s.sonar_status()
            self.assertEqual((st2.trigger.direction, st2.trigger.output_event), ("output", 2))
            s.disable_external_trigger()
            self.assertFalse(s.sonar_status().trigger.enabled)
            # Verify exact wire payloads captured
            trig_in = [b for k, b in state["frames"] if k == net.ENABLE_TRIGGER]
            trig_out = [b for k, b in state["frames"] if k == net.ENABLE_TRIGGER_OUTPUT]
            self.assertEqual(trig_in, [b"\x0f", b"\x64"])
            self.assertEqual(trig_out, [struct.pack(">I", 2)])

    def test_trigger_rejected_when_not_present(self):
        port, _, close = _start_mock_sonar(external_trigger=False, temperature=None)
        self.addCleanup(close)
        with sdk.open(f"127.0.0.1:{port}", sync_clock=False) as s:
            self.assertFalse(s.external_trigger_present)
            self.assertIsNone(s.temperature())
            with self.assertRaises(net.NetError):
                s.enable_external_trigger(10)


class TestImaging(unittest.TestCase):
    def test_resolution_policy_and_range_resolution(self):
        cfg, ping = _synthetic_head_and_ping()
        img_hi, geo_hi = image.rtheta(cfg, ping, res_policy="high")
        img_md, geo_md = image.rtheta(cfg, ping, res_policy="medium")
        img_lo, geo_lo = image.rtheta(cfg, ping, res_policy="low")
        self.assertGreater(img_hi.shape[0], img_md.shape[0])
        self.assertGreater(img_md.shape[0], img_lo.shape[0])
        _, geo_res = image.rtheta(cfg, ping, range_resolution=0.05)
        self.assertAlmostEqual(float(geo_res["res"]), 0.05, delta=0.015)

    def test_xy_size_preserves_aspect_and_fits(self):
        cfg, ping = _synthetic_head_and_ping()
        img, geo = image.xy(cfg, ping, crop=True, xy_size=(320, 240))
        self.assertLessEqual(img.shape[1], 330)
        self.assertLessEqual(img.shape[0], 250)
        self.assertGreater(img.shape[0], 50)
        self.assertTrue(img.any())

    def test_clipping_and_noise_thresholds(self):
        cfg, ping = _synthetic_head_and_ping()
        base, _ = image.rtheta(cfg, ping, smooth=False)
        self.assertGreater(int(base.max()), 0)
        zero_noise, _ = image.rtheta(cfg, ping, smooth=False, noise_threshold=1.0)
        zero_clip, _ = image.rtheta(cfg, ping, smooth=False, clipping_threshold=0.0)
        self.assertEqual(int(zero_noise.max()), 0)
        self.assertEqual(int(zero_clip.max()), 0)
        clipped, _ = image.rtheta(cfg, ping, smooth=False, clipping_threshold=0.5)
        self.assertLess(int(clipped.max()), int(base.max()))

    def test_sound_speed_override_does_not_mutate_head(self):
        cfg, ping = _synthetic_head_and_ping()
        orig_c = cfg.sound_speed
        _, geo_salt = image.rtheta(cfg, ping, sound_speed=1540)
        _, geo_fresh = image.rtheta(cfg, ping, sound_speed=1480)
        self.assertEqual(cfg.sound_speed, orig_c)
        self.assertNotEqual(tuple(geo_salt["fov"]), tuple(geo_fresh["fov"]))
        # Also works on Frame
        fr = frame.from_rtheta(ping, np.ones((20, 16), np.uint16),
                               {"ranges": np.linspace(10.0, 1.0, 20), "angles": np.linspace(-0.5, 0.5, 16)}, 1500.0)
        _, fgeo = frame.render(None, fr, "rtheta", sound_speed=1650.0)
        self.assertAlmostEqual(float(fgeo["ranges"][0]), 11.0, places=3)

    def test_range_profile_max_and_first(self):
        ranges = np.linspace(10.0, 1.0, 10, dtype=np.float32)      # row 0 = 10 m, row 9 = 1 m
        angles = np.deg2rad(np.array([-20.0, 0.0, 20.0], dtype=np.float32))
        img = np.zeros((10, 3), dtype=np.uint16)
        img[7, 0] = 2000   # 3 m
        img[2, 0] = 5000   # 8 m (stronger)
        img[5, 1] = 1500   # 5 m
        # col 2 stays below threshold
        rp_max = image.range_profile_from_rtheta(img, ranges, angles, threshold=1000, start_range=0.0, mode="max")
        rp_first = image.range_profile_from_rtheta(img, ranges, angles, threshold=1000, start_range=0.0, mode="first")
        self.assertEqual(rp_max.valid.tolist(), [True, True, False])
        self.assertAlmostEqual(float(rp_max.ranges[0]), 8.0, places=3)
        self.assertAlmostEqual(float(rp_first.ranges[0]), 3.0, places=3)
        self.assertEqual(int(rp_max.intensities[0]), 5000)
        self.assertTrue(np.isnan(rp_max.ranges[2]))
        # start_range excludes the 3 m echo
        rp_sr = image.range_profile_from_rtheta(img, ranges, angles, threshold=1000, start_range=4.0, mode="first")
        self.assertAlmostEqual(float(rp_sr.ranges[0]), 8.0, places=3)
        xs, ys = rp_max.to_xy(valid_only=True)
        self.assertEqual(xs.size, 2)
        self.assertEqual(ys.size, 2)
        # End-to-end on synthetic Head + Ping
        cfg, ping = _synthetic_head_and_ping()
        rp = image.range_profile(cfg, ping, threshold=500, start_range=1.5)
        self.assertEqual(rp.count, 128)
        self.assertTrue(rp.valid.any())


class TestServerClientGui(unittest.TestCase):
    def test_server_and_client_commands(self):
        try:
            import zmq  # noqa: F401
        except ImportError:
            self.skipTest("no pyzmq")
        from opensonar.client import Client
        from opensonar.server import Server
        port, _, close_sonar = _start_mock_sonar(external_trigger=True, temperature=29.5)
        self.addCleanup(close_sonar)
        srv = Server("127.0.0.1", 0, 0)
        done = threading.Event()
        t = threading.Thread(target=srv.serve, args=(done,), daemon=True)
        t.start()
        self.addCleanup(t.join, 5)
        self.addCleanup(done.set)
        with Client(f"tcp://127.0.0.1:{srv.rep_port}") as c:
            info = c.connect(f"127.0.0.1:{port}", sync_clock=False)
            self.assertTrue(info["external_trigger_present"])
            self.assertTrue(info["supports_status"])
            self.assertAlmostEqual(c.sonar_status()["temperature"], 29.5)
            self.assertEqual(c.sound_speed(0, "freshwater")["sound_speed"], 1480)
            self.assertEqual(c.ping_interval(0, 120)["ping_interval"], 120)
            self.assertEqual(c.trigger("input", delay_ms=25)["delay_ms"], 25)
            self.assertEqual(c.trigger("disable")["mode"], "disable")
            im = c.image(True, True, kinds=["xy", "rtheta"], res_policy="medium",
                         noise_threshold=0.05, clipping_threshold=0.95, sound_speed=1490)
            self.assertEqual(im["image_opts"]["res_policy"], "medium")
            self.assertEqual(im["image_opts"]["sound_speed"], 1490.0)
            c.start([0], image=["xy", "rtheta"])
            # Wait briefly for a ping so range_profile has data
            import time
            end = time.monotonic() + 5.0
            rp = None
            while time.monotonic() < end:
                try:
                    rp = c.range_profile(0, threshold=500, start_range=1.5)
                    break
                except Exception:
                    time.sleep(0.05)
            self.assertIsNotNone(rp)
            self.assertEqual(rp["count"], 128)
            c.stop()


@pytest.mark.skipif(importlib.util.find_spec("pytestqt") is None, reason="no pytest-qt")
def test_gui_controls_and_profile_overlay(qtbot):
    import pytest
    pytest.importorskip("zmq")
    pytest.importorskip("PySide6")
    pytest.importorskip("pyqtgraph")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6 import QtCore
    from opensonar.gui import Service, build
    from opensonar.server import Server

    port, _, close_sonar = _start_mock_sonar(external_trigger=True, temperature=36.0)
    srv = Server("127.0.0.1", 0, 0)
    done = threading.Event()
    t = threading.Thread(target=srv.serve, args=(done,), daemon=True)
    t.start()
    d = tempfile.TemporaryDirectory()
    try:
        settings = QtCore.QSettings(os.path.join(d.name, "gui.ini"), QtCore.QSettings.IniFormat)
        w = build(Service(rep_port=srv.rep_port, pub_port=srv.pub_port, spawn=False), settings)
        qtbot.addWidget(w)
        assert not w.sound_speed.isEnabled()
        assert not w.btn_trig_apply.isEnabled()
        assert w.connect_to(f"127.0.0.1:{port}", sync_clock=False)
        assert w.sound_speed.isEnabled()
        assert w.ping_interval.isEnabled()
        assert w.btn_trig_apply.isEnabled()
        # Temperature & Sonar Info panel telemetry
        w.refresh_status()
        assert "36.0" in w.status_temp.text()
        assert "36.0" in w.info_temp.text()
        assert "2058" in w.info_device.text() and "6262" in w.info_device.text()
        # Live controls
        w.fluid.setCurrentIndex(w.fluid.findData(1480))
        assert w.sound_speed.value() == 1480
        assert "1480 m/s" in w.info_speed.text()
        w.ping_interval.setValue(200)
        w.apply_ping_interval()
        assert "200 ms" in w.info_interval.text()
        w.trig_mode.setCurrentIndex(w.trig_mode.findData("input"))
        w.trig_delay.setValue(10)
        w.apply_trigger()
        assert w.c.sonar_status()["trigger"]["delay_ms"] == 10
        assert "Input (delay 10 ms)" in w.info_trigger.text()
        # Imaging options + range profile overlay
        w.res_policy.setCurrentIndex(w.res_policy.findData("medium"))
        w.profile_on.setChecked(True)
        w.btn_start.click()
        qtbot.waitUntil(lambda: w.views[0].last is not None and w.info_profile.text() != "Off", timeout=8000)
        w.btn_stop.click()
        w.close()
    finally:
        done.set()
        t.join(5)
        close_sonar()
        d.cleanup()
