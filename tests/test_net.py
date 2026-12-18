"""Network driver (opensonar.net) against the emulated sonar (tools/sonar_emulator.py).

Tests without samples/ use synthetic messages; the others are skipped without the .son files.
"""
import dataclasses
import os
import socket
import struct
import sys
import threading
import time
import unittest
import xml.etree.ElementTree as ET

import numpy as np

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, os.path.join(ROOT, "tools"))
from opensonar import net  # noqa: E402
from opensonar.son import SonFile, HeadConfig, Transducer  # noqa: E402
from opensonar.image import xy, rtheta  # noqa: E402

FILES = {
    "MB2250-45": os.path.join(ROOT, "samples", "swimmer.son"),
    "P900-130": os.path.join(ROOT, "samples", "exp1.son"),
    "M900-130": os.path.join(ROOT, "samples", "extra", "M900-130-Bridge-pilings-and-exposed-cabling.son"),
}


class TestCodec(unittest.TestCase):
    def test_round_trip(self):
        rng = np.random.default_rng(1)
        for a in (rng.integers(0, 4096, 5000), 2048 + rng.integers(-20, 20, 5000),
                  np.full(7, 0x800), np.arange(4096)):
            a = a.astype(np.uint16)
            self.assertTrue(np.array_equal(net.decompress(net.compress(a), a.size), a))

    def test_rules(self):
        # 5-bit mode with base 0x800 (word 0x4400), 3 deltas; then a literal; then 7-bit mode
        w = [0x4400, 0x8000 | 1 | 2 << 5 | 3 << 10, 0x0123, 0x6400, 0x8000 | 100 | 5 << 8]
        self.assertEqual(net.decompress(w, 6).tolist(), [0x801, 0x802, 0x803, 0x123, 0x800 + 100, 0x805])

    def test_missing_and_extra(self):
        w = [0x4400, 0x8000 | 1 | 2 << 5 | 3 << 10]
        self.assertEqual(net.decompress(w, 2).tolist(), [0x801, 0x802])
        self.assertEqual(net.decompress(w, 5).tolist(), [0x801, 0x802, 0x803, 0x800, 0x800])

    def test_no_mode(self):
        with self.assertRaises(net.NetError):
            net.decompress([0x8001], 3)


class TestMessages(unittest.TestCase):
    def test_header(self):
        m = net.message(net.PING_REQ, struct.pack(">III", 0, 0x21, 0xFFFFFFFF), 7)
        self.assertEqual(len(m), 26)
        self.assertEqual(net.read_header(m), (26, 1, net.PING_REQ, 7))

    def test_xml_with_attachments(self):
        m = net.xml_message(net.PING_RES, ET.Element("Ping", Head="2"), [b"ab", b"cde"], 3)
        self.assertTrue(m[14 + 4:].startswith(b"<message><Ping"))
        el, attachments = net.read_xml(m[14:])
        self.assertEqual((el.tag, el.get("Head"), attachments), ("Ping", "2", [b"ab", b"cde"]))

    def test_ping_iq_compressed_and_big_endian(self):
        cfg = HeadConfig("x", 0, 10, 0, 0, 0, 1500, np.zeros(1, np.complex64), np.ones(1, np.float32))
        cfg.transducers = [Transducer(0, 1, 1, 0), Transducer(1, 1, 1, 1)]
        i0, q0 = np.arange(10, dtype=np.uint16) + 2000, np.arange(10, dtype=np.uint16) + 100
        i1 = np.arange(10, dtype=np.uint16) * 7
        ping = ET.Element("Ping", Head="0", Number="5", Timestamp="100.25", WindowStart="1", WindowStop="9")
        d = ET.SubElement(ping, "Data", Samples="10")
        ET.SubElement(d, "Transducer", ID="1", Attachment="2")                      # no ByteOrder → BE
        ET.SubElement(d, "Transducer", ID="0", I_AttachmentCompressed="0", Q_AttachmentCompressed="1",
                      ByteOrder="LITTLE")
        attachments = [net.compress(i0).astype("<u2").tobytes(), net.compress(q0).astype("<u2").tobytes(),
                       i1.astype(">u2").tobytes()]
        p = net.ping_from_xml(ping, attachments, cfg, clock_offset=0.5)
        self.assertEqual((p.number, p.timestamp, p.range_start, p.range_stop), (5, 99.75, 1.0, 9.0))
        self.assertTrue(np.array_equal(p.signals[0], i0) and np.array_equal(p.signals_q[0], q0))
        self.assertTrue(np.array_equal(p.signals[1], i1) and p.signals_q[1].size == 0)

    def test_ping_without_window_attrs(self):
        """P900-130 (fw 6262) omits WindowStart/WindowStop on <Ping>; derive from head window + Samples."""
        cfg = HeadConfig("P900-130", 0.62, 100.0, 10.0, 0.25, 900000, 1540,
                         np.zeros(1, np.complex64), np.ones(128, np.float32), {"u32_a": 1200000})
        cfg.window_start, cfg.window_stop = 1.0, 10.0
        cfg.transducers = [Transducer(0, 1200000, 600000, 0)]
        samples = np.full(14025, 2048, dtype=np.uint16)
        ping = ET.Element("Ping", Head="0", Number="0", Timestamp="165.329")
        d = ET.SubElement(ping, "Data", Samples="14025")
        ET.SubElement(d, "Transducer", ID="0", Attachment="0", ByteOrder="LITTLE")
        p = net.ping_from_xml(ping, [samples.astype("<u2").tobytes()], cfg, clock_offset=0.0)
        self.assertAlmostEqual(p.range_start, 1.0, places=3)
        self.assertAlmostEqual(p.range_stop, 10.0, places=2)

    def test_no_connection(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()                                  # free port, nobody listening
        with self.assertRaises(net.NetError):
            net.NetSonar(f"127.0.0.1:{port}")


def _start_mock_sonar():
    """Minimal TCP sonar server implementing SettingsReq/Update/Commit/TimeReq (no .son file required)."""
    state = {
        "ip": "192.168.1.45", "mask": "255.255.255.0", "gateway": "",
        "dhcp_client": False, "dhcp_server": True, "multicast": "", "multicast_port": 0,
        "commits": [],
    }
    pulse = np.zeros(8, ">f4").tobytes()
    norm = np.ones(4, ">f4").tobytes()

    def build_network(parent):
        n = ET.SubElement(parent, "network")
        ET.SubElement(n, "ipv4", addr=state["ip"], mask=state["mask"], gateway=state["gateway"])
        ET.SubElement(n, "dhcpserver", enabled="true" if state["dhcp_server"] else "false")
        ET.SubElement(n, "dhcpclient", enabled="true" if state["dhcp_client"] else "false")
        if state["multicast"]:
            ET.SubElement(n, "multicast", addr=state["multicast"], port=str(state["multicast_port"]))

    def build_full():
        sonar = ET.Element("Sonar", Type="291", SerialNumber="2058")
        ET.SubElement(sonar, "Name").text = "P900-130"
        ET.SubElement(sonar, "Revision", Firmware="6262", FPGA="0")
        build_network(sonar)
        h = ET.SubElement(sonar, "Head", id="0", Enabled="1", CenterFreq="900000", RxSampFreq="1200000",
                          TxSampFreq="24000000", ElementSpacing="0.00089", MaxRange="100", MinRange="0.62",
                          HeadType="4")
        ET.SubElement(h, "Name").text = "P900-130"
        ET.SubElement(h, "Settings", WindowStart="1.0", WindowStop="10.0", Gain="10.0", TVG="0.25", SoundSpeed="1500")
        ET.SubElement(h, "Pulse", StartFreq="600000", StopFreq="300000", TBW="1.0", Samples="4", Attachment="0")
        ET.SubElement(h, "Normalization", Len="4", Attachment="1")
        ET.SubElement(h, "Transducer", id="0", HighFreq="1200000", LowFreq="600000", Orientation="RIGHT")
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
                    if kind == net.SETTINGS_REQ:
                        mask = struct.unpack_from(">I", body)[0]
                        if mask == net.MASK_NETWORK:
                            root = ET.Element("Sonar")
                            build_network(root)
                            conn.sendall(net.xml_message(net.SETTINGS_UPDATE, root, (), ident))
                        else:
                            conn.sendall(net.xml_message(net.SETTINGS_UPDATE, build_full(), (pulse, norm), ident))
                    elif kind == net.SETTINGS_UPDATE:
                        root, _ = net.read_xml(body)
                        n = root.find("network")
                        if n is not None:
                            ipv4 = n.find("ipv4")
                            if ipv4 is not None:
                                state["ip"] = ipv4.get("addr", state["ip"])
                                state["mask"] = ipv4.get("mask", state["mask"])
                                state["gateway"] = ipv4.get("gateway", state["gateway"])
                            ds = n.find("dhcpserver")
                            if ds is not None:
                                state["dhcp_server"] = ds.get("enabled", "").lower() == "true"
                            dc = n.find("dhcpclient")
                            if dc is not None:
                                state["dhcp_client"] = dc.get("enabled", "").lower() == "true"
                                if state["dhcp_client"]:
                                    state["dhcp_server"] = False
                            mc = n.find("multicast")
                            if mc is not None:
                                state["multicast"] = mc.get("addr", "")
                                state["multicast_port"] = int(mc.get("port", "0"))
                    elif kind == net.SETTINGS_COMMIT:
                        mode = struct.unpack_from(">I", body)[0]
                        state["commits"].append(mode)
                        if mode == net.COMMIT_FACTORY:
                            state.update(ip="192.168.1.45", mask="255.255.255.0", gateway="",
                                         dhcp_client=False, dhcp_server=True, multicast="", multicast_port=0)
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


class TestNetworkSettings(unittest.TestCase):
    def test_validation_rejects_bad_configs(self):
        for bad in (
            net.NetworkSettings(ip="999.1.1.1", mask="255.255.255.0"),
            net.NetworkSettings(ip="0.0.0.0", mask="255.255.255.0"),
            net.NetworkSettings(ip="224.0.0.1", mask="255.255.255.0"),
            net.NetworkSettings(ip="192.168.2.45", mask="255.0.255.0"),
            net.NetworkSettings(ip="192.168.2.45", mask="255.255.255.255"),
            net.NetworkSettings(ip="192.168.2.45", mask="255.255.255.0", gateway="not-an-ip"),
            net.NetworkSettings(ip="192.168.2.45", mask="255.255.255.0", dhcp_client=True, dhcp_server=True),
            net.NetworkSettings(ip="192.168.2.45", mask="255.255.255.0", multicast="192.168.2.1"),
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                net.validate_network_settings(bad)

    def test_xml_serialization_matches_wire_format(self):
        el = net.network_to_xml(net.NetworkSettings(ip="192.168.2.45", mask="255.255.255.0", gateway="192.168.2.1",
                                                    dhcp_client=False, dhcp_server=False))
        parsed = net.network_from_xml(el)
        self.assertEqual((parsed.ip, parsed.mask, parsed.gateway, parsed.dhcp_client, parsed.dhcp_server),
                         ("192.168.2.45", "255.255.255.0", "192.168.2.1", False, False))
        dhcp_el = net.network_to_xml(net.NetworkSettings(dhcp_client=True, dhcp_server=False))
        self.assertIsNone(dhcp_el.find("network/ipv4"))
        self.assertEqual(dhcp_el.find("network/dhcpclient").get("enabled"), "true")

    def test_round_trip_driver_sdk_server_and_cli(self):
        from opensonar import cli, sdk
        port, state, close = _start_mock_sonar()
        self.addCleanup(close)
        with net.NetSonar(f"127.0.0.1:{port}", sync_clock=False) as s:
            self.assertEqual(s.network.ip, "192.168.1.45")
            self.assertTrue(s.network.dhcp_server)
            updated = s.set_network_settings(ip="192.168.2.45", mask="255.255.255.0", dhcp_server=False)
            self.assertEqual((updated.ip, updated.mask, updated.dhcp_server, updated.dhcp_client),
                             ("192.168.2.45", "255.255.255.0", False, False))
            self.assertEqual(state["commits"], [net.COMMIT_SAVE])
            dhcp = s.set_network_settings(dhcp_client=True)
            self.assertTrue(dhcp.dhcp_client)
            self.assertFalse(dhcp.dhcp_server)
            reverted = s.revert_factory_settings()
            self.assertEqual((reverted.ip, reverted.dhcp_client, reverted.dhcp_server), ("192.168.1.45", False, True))
            self.assertEqual(state["commits"][-1], net.COMMIT_FACTORY)
        # CLI read + set + factory reset
        lines = []
        cli.sonar_ip(f"127.0.0.1:{port}", ip="192.168.2.45", dhcp_server=False, out=lines.append)
        self.assertTrue(any("192.168.2.45" in ln for ln in lines))
        # SDK LiveSonar wrapper
        with sdk.open(f"127.0.0.1:{port}", sync_clock=False) as s:
            self.assertEqual(s.network_settings().ip, "192.168.2.45")
            self.assertEqual(s.revert_factory_settings().ip, "192.168.1.45")


def _emulator(path, **kw):
    from sonar_emulator import Emulator
    emu = Emulator(path, **kw)
    emu.quiet = True
    threading.Thread(target=emu.serve_tcp, args=(0,), daemon=True).start()
    while emu.tcp_port is None:
        time.sleep(0.01)
    return emu


class TestAgainstEmulator(unittest.TestCase):
    N_PINGS = 2

    def _compare(self, model, compress):
        path = FILES[model]
        if not os.path.exists(path):
            self.skipTest(f"no {path}")
        emu = _emulator(path, compress_signal=compress)
        son = SonFile(path)
        with net.NetSonar(f"127.0.0.1:{emu.tcp_port}") as s:
            self.assertEqual((s.sonar_type, s.serial, s.firmware), (son.sonar_type, son.serial, son.firmware))
            self.assertEqual(s.heads[0].model, son.heads[0].model)
            self.assertLess(abs(s.clock_offset), 0.5)
            for i in range(self.N_PINGS):
                p, q = s.ping(0), son.ping(i)
                self.assertEqual(p.number, q.number)
                self.assertLess(abs(p.timestamp - q.timestamp), 0.01)
                for a, b in zip(p.signals, q.signals):
                    self.assertTrue(np.array_equal(a, b))
                # a live ping is not padded to its window, a recorded one is (as the reference software
                # does): compare with the recorded ping taken as live
                q = dataclasses.replace(q, pad_to_window=False)
                for render in (xy, rtheta):
                    with self.subTest(model=model, compressed=compress, ping=i, kind=render.__name__):
                        self.assertTrue(np.array_equal(render(s.heads[0], p)[0], render(son.heads[0], q)[0]))

    def test_mb2250(self):
        self._compare("MB2250-45", False)

    def test_mb2250_compressed(self):
        self._compare("MB2250-45", True)

    def test_p900(self):
        self._compare("P900-130", False)

    def test_p900_compressed(self):
        self._compare("P900-130", True)

    def test_m900(self):
        self._compare("M900-130", False)

    def test_m900_compressed(self):
        self._compare("M900-130", True)

    def test_iq(self):
        path = FILES["MB2250-45"]
        if not os.path.exists(path):
            self.skipTest(f"no {path}")
        son = SonFile(path)
        for compress in (False, True):
            emu = _emulator(path, compress_signal=compress, iq=True)
            with net.NetSonar(f"127.0.0.1:{emu.tcp_port}") as s:
                p, q = s.ping(0), son.ping(0)
                for a, b, aq in zip(p.signals, q.signals, p.signals_q):
                    self.assertTrue(np.array_equal(a, b))
                    self.assertTrue(np.array_equal(aq, 4095 - b.astype(np.int32)))

    def test_settings(self):
        path = FILES["P900-130"]
        if not os.path.exists(path):
            self.skipTest(f"no {path}")
        emu = _emulator(path)
        with net.NetSonar(f"127.0.0.1:{emu.tcp_port}") as s:
            s.adjust_range(0, 1.0, 3.0)
            s.adjust_gain(0, 7.5)
            s.adjust_tvg(0, 0.5)
            p = s.ping(0)                      # same TCP connection: the settings arrive before the request
            self.assertEqual((emu.settings["Gain"], emu.settings["TVG"]), (7.5, 0.5))
            self.assertAlmostEqual(p.range_start, 1.0, places=2)
            self.assertAlmostEqual(p.range_stop, 3.0, places=2)
            c = s.heads[0]
            n = round((p.range_stop - p.range_start) * 2 / c.sound_speed * c.transducers[0].high_freq)
            self.assertLessEqual(abs(p.signals[0].size - n), 1)
            self.assertEqual(xy(c, p)[0].ndim, 2)

    def test_clock_offset(self):
        path = FILES["MB2250-45"]
        if not os.path.exists(path):
            self.skipTest(f"no {path}")
        emu = _emulator(path, clock_offset=100.0)
        with net.NetSonar(f"127.0.0.1:{emu.tcp_port}") as s:
            self.assertAlmostEqual(s.clock_offset, 100.0, delta=0.05)
            # the ping comes in the sonar clock; corrected, it is back to the recorded time
            self.assertAlmostEqual(s.ping(0).timestamp, SonFile(path).ping(0).timestamp, delta=0.05)


class TestDiscovery(unittest.TestCase):
    def test_finds_emulator(self):
        path = FILES["MB2250-45"]
        if not os.path.exists(path):
            self.skipTest(f"no {path}")
        try:
            t = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            t.bind(("", net.PORT))
            t.close()
        except OSError:
            self.skipTest("UDP port 1149 busy")
        emu = _emulator(path)
        stop = threading.Event()
        t = threading.Thread(target=emu.serve_discovery, args=(emu.tcp_port, stop), daemon=True)
        t.start()
        self.addCleanup(t.join, 2)
        self.addCleanup(stop.set)
        time.sleep(0.3)
        found = net.discover(1.5)
        self.assertTrue(any(a.get("Port") == str(emu.tcp_port) for a in found), found)


if __name__ == "__main__":
    unittest.main()


M900 = os.path.join(ROOT, "samples", "extra", "M900-130-Bridge-pilings-and-exposed-cabling.son")


@unittest.skipUnless(os.path.exists(M900), "no samples/extra/M900-130-Bridge-...son")
class TestLiveRThetaRows(unittest.TestCase):
    """Live pings are not padded to the window, recorded ones are -- as the reference software does.

    Measured with the reference software through the emulator, M900-130 at 1.0-4.9 m: the ping has
    6089 samples (fewer than the window implies at its sound speed), and the R-Theta has 243 rows of
    0.016047 m from 4.3809 m down to 0.4975 m. Read from the file, the same recording pads (853 rows).
    """

    def test_m900_live_rows_match_the_reference(self):
        import opensonar
        from sonar_emulator import Emulator
        emu = Emulator(M900, compress_signal=True)
        emu.quiet = True
        threading.Thread(target=emu.serve_tcp, args=(0,), daemon=True).start()
        while emu.tcp_port is None:
            time.sleep(0.01)
        with opensonar.open(f"127.0.0.1:{emu.tcp_port}") as s:
            h = s.heads[0]
            h.adjust_range(1.0, 4.9)
            p = h.ping()
            img, geo = h.image(p, "rtheta")
        self.assertFalse(p.pad_to_window)
        self.assertEqual(p.signals[0].size, 6089)
        self.assertEqual(img.shape[0], 243)
        self.assertAlmostEqual(float(geo["res"]), 0.016047, places=5)
        # the rows are offset by ONE row from the reference here (frame shift 31 against its 30;
        # start x frame rate = 30.96): still open, so it is bounded, not hidden
        self.assertLessEqual(abs(float(geo["ranges"][0]) - 4.3809), float(geo["res"]) + 1e-4)
        self.assertLessEqual(abs(float(geo["ranges"][-1]) - 0.4975), float(geo["res"]) + 1e-4)

    def test_m900_file_still_pads(self):
        import opensonar
        with opensonar.open(M900) as s:
            h = s.heads[0]
            img, geo = h.image(h.ping(0), "rtheta")
        self.assertEqual(img.shape[0], 853)                         # the reference software: 853 too
        self.assertAlmostEqual(float(geo["res"]), 0.050898, places=5)
