"""Tests for reliable sonar discovery: multi-burst UDP retries, BlueView OUI ARP candidates,
TCP-1149 fallback when UDP is blocked, non-sonar filtering, connected-sonar retention, and GUI states.

Runs entirely without local .son sample files or real hardware.
"""
import importlib.util
import os
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
import xml.etree.ElementTree as ET

import numpy as np
import pytest

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "src"))

from opensonar import net  # noqa: E402


def _start_minimal_tcp_sonar():
    """TCP-only mock P900 sonar (no UDP responder) to verify TCP fallback & Server probing."""
    pulse = np.zeros(8, ">f4").tobytes()
    norm = np.ones(4, ">f4").tobytes()
    sonar = ET.Element("Sonar", Type="291", SerialNumber="2058")
    ET.SubElement(sonar, "Name").text = "P900-130"
    ET.SubElement(sonar, "Revision", Firmware="6262", FPGA="0")
    h = ET.SubElement(sonar, "Head", id="0", Enabled="1", CenterFreq="900000", RxSampFreq="1200000",
                      TxSampFreq="24000000", ElementSpacing="0.00089", MaxRange="100", MinRange="0.62",
                      HeadType="4")
    ET.SubElement(h, "Name").text = "P900-130"
    ET.SubElement(h, "Settings", WindowStart="1.0", WindowStop="10.0", Gain="10.0", TVG="0.25", SoundSpeed="1540")
    ET.SubElement(h, "Pulse", StartFreq="600000", StopFreq="300000", TBW="1.0", Samples="4", Attachment="0")
    ET.SubElement(h, "Normalization", Len="4", Attachment="1")
    ET.SubElement(h, "Transducer", id="0", HighFreq="1200000", LowFreq="600000", Orientation="RIGHT")

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    port = srv.getsockname()[1]
    stop = threading.Event()
    srv.settimeout(0.2)

    def serve_conn(conn):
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
                        conn.sendall(net.xml_message(net.SETTINGS_UPDATE, sonar, (pulse, norm), ident))
                    elif kind == net.TIME_REQ:
                        conn.sendall(net.message(net.TIME_RES, body[:6] + body[:6], ident))
        except OSError:
            pass
        finally:
            conn.close()

    def loop():
        while not stop.is_set():
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=serve_conn, args=(conn,), daemon=True).start()

    threading.Thread(target=loop, daemon=True).start()
    return port, lambda: (stop.set(), srv.close())


class TestReliableDiscovery(unittest.TestCase):
    def test_multi_burst_udp_recovers_from_dropped_packets(self):
        """A sonar that drops the first 2 DiscoveryRequests is still found by periodic retries."""
        u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        u.bind(("127.0.0.1", 0))
        uport = u.getsockname()[1]
        u.settimeout(0.1)
        stop = threading.Event()
        seen = []

        def responder():
            while not stop.is_set():
                try:
                    data, addr = u.recvfrom(2048)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if len(data) < 22:
                    continue
                counter = struct.unpack_from(">I", data)[0]
                _, _, kind, ident = net.read_header(data[8:])
                if kind == net.DISCOVERY_REQ:
                    seen.append(counter)
                    if len(seen) >= 3:                 # drop first 2 requests
                        el = ET.Element("DiscoveryResponse", Host="127.0.0.1", Port=str(uport),
                                        UUID="retry-test-uuid")
                        u.sendto(net.udp_envelope(counter, net.xml_message(net.DISCOVERY_RES, el, (), ident)), addr)

        t = threading.Thread(target=responder, daemon=True)
        t.start()
        self.addCleanup(lambda: (stop.set(), u.close(), t.join(2)))
        found = net.discover(timeout=1.0, port=uport, hints=[f"127.0.0.1:{uport}"],
                             tcp_fallback=False, retry_interval=0.15)
        self.assertGreaterEqual(len(seen), 3)
        self.assertTrue(any(a.get("UUID") == "retry-test-uuid" and a.get("Via") == "udp" for a in found), found)

    def test_arp_blueview_oui_and_subnet_candidates(self):
        arp_text = (
            "IP address       HW type     Flags       HW address            Mask     Device\n"
            "192.168.2.2      0x1         0x2         2c:cf:67:1d:29:93     *        eth0\n"
            "192.168.2.77     0x1         0x2         00:0c:c6:77:b2:3c     *        eth0\n"
            "192.168.2.88     0x1         0x0         00:0c:c6:11:22:33     *        eth0\n"
            "10.9.9.9         0x1         0x2         00:0c:c6:aa:bb:cc     *        eth1\n"
        )
        with tempfile.NamedTemporaryFile("w", delete=False) as f:
            f.write(arp_text)
            arp_path = f.name
        self.addCleanup(os.unlink, arp_path)
        self.assertEqual(net._arp_blueview_ips(arp_path), ["192.168.2.77", "10.9.9.9"])
        ifaces = [("127.0.0.1", "255.0.0.0"), ("192.168.2.1", "255.255.255.0")]
        cands = net._local_candidates(ifaces, hints=["192.168.2.99"], port=net.PORT, arp_path=arp_path)
        by_ip = {h: (p, b) for h, p, b in cands}
        # .45 on active /24, complete BlueView OUI on local subnet, and explicit hint — bound to 192.168.2.1
        self.assertEqual(by_ip["192.168.2.45"], (net.PORT, "192.168.2.1"))
        self.assertEqual(by_ip["192.168.2.77"], (net.PORT, "192.168.2.1"))
        self.assertEqual(by_ip["192.168.2.99"], (net.PORT, "192.168.2.1"))
        # Off-subnet ARP entry is NOT probed (prevents routing out default gateway)
        self.assertNotIn("10.9.9.9", by_ip)
        self.assertNotIn("192.168.2.88", by_ip)

    def test_tcp_fallback_and_non_sonar_filtering(self):
        try:
            import zmq  # noqa: F401
        except ImportError:
            self.skipTest("no pyzmq")
        from opensonar.client import Client
        from opensonar.server import Server

        sonar_port, close_sonar = _start_minimal_tcp_sonar()
        self.addCleanup(close_sonar)

        # Plain TCP server that is NOT a BlueView sonar (closes immediately)
        bogus = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        bogus.bind(("127.0.0.1", 0))
        bogus.listen(2)
        bogus_port = bogus.getsockname()[1]
        stop_b = threading.Event()
        bogus.settimeout(0.2)

        def bogus_loop():
            while not stop_b.is_set():
                try:
                    c, _ = bogus.accept()
                    c.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")
                    c.close()
                except socket.timeout:
                    continue
                except OSError:
                    break

        threading.Thread(target=bogus_loop, daemon=True).start()
        self.addCleanup(lambda: (stop_b.set(), bogus.close()))

        # Low-level discover finds TCP fallback
        raw = net.discover(timeout=0.2, hints=[f"127.0.0.1:{sonar_port}"], tcp_fallback=True)
        self.assertTrue(any(a["Host"] == "127.0.0.1" and int(a["Port"]) == sonar_port and a["Via"] == "tcp"
                            for a in raw), raw)

        # Server cmd_discover probes in parallel, keeps real sonar, drops bogus HTTP listener,
        # and retains currently connected sonar even if UDP discovery is silent
        srv = Server("127.0.0.1", 0, 0)
        done = threading.Event()
        t = threading.Thread(target=srv.serve, args=(done,), daemon=True)
        t.start()
        self.addCleanup(t.join, 5)
        self.addCleanup(done.set)
        with Client(f"tcp://127.0.0.1:{srv.rep_port}") as c:
            found = c.discover(timeout=0.2, hints=[f"127.0.0.1:{sonar_port}", f"127.0.0.1:{bogus_port}"])
            ports = {int(a["Port"]): a for a in found if a["Host"] == "127.0.0.1"}
            self.assertIn(sonar_port, ports)
            self.assertEqual(ports[sonar_port]["Model"], "P900-130")
            self.assertEqual(ports[sonar_port]["Serial"], "2058")
            self.assertNotIn(bogus_port, ports)

            # While connected, discover still reports it with Connected=True
            c.connect(f"127.0.0.1:{sonar_port}", sync_clock=False)
            found2 = c.discover(timeout=0.2, tcp_fallback=False)
            mine = [a for a in found2 if a["Host"] == "127.0.0.1" and int(a["Port"]) == sonar_port]
            self.assertTrue(mine and mine[0].get("Connected") is True, found2)


@pytest.mark.skipif(importlib.util.find_spec("pytestqt") is None, reason="no pytest-qt")
def test_gui_discover_uses_ip_hint_and_shows_connected(qtbot):
    import pytest
    pytest.importorskip("zmq")
    pytest.importorskip("PySide6")
    pytest.importorskip("pyqtgraph")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6 import QtCore
    from opensonar.gui import Service, build
    from opensonar.server import Server

    sonar_port, close_sonar = _start_minimal_tcp_sonar()
    srv = Server("127.0.0.1", 0, 0)
    done = threading.Event()
    t = threading.Thread(target=srv.serve, args=(done,), daemon=True)
    t.start()
    d = tempfile.TemporaryDirectory()
    try:
        settings = QtCore.QSettings(os.path.join(d.name, "gui.ini"), QtCore.QSettings.IniFormat)
        w = build(Service(rep_port=srv.rep_port, pub_port=srv.pub_port, spawn=False), settings)
        qtbot.addWidget(w)
        # Put TCP-only mock sonar into IP box -> Discover finds it via hint + TCP fallback
        w.ip.setText(f"127.0.0.1:{sonar_port}")
        w.discover()
        rows = [[w.found.item(r, k).text() for k in range(4)] for r in range(w.found.rowCount())]
        mine = [r for r in rows if r[2] == f"127.0.0.1:{sonar_port}"]
        assert mine and mine[0][0] == "P900-130" and mine[0][3] == "free"
        # Connect -> Discover shows "connected"
        assert w.connect_to(f"127.0.0.1:{sonar_port}", sync_clock=False)
        w.discover()
        rows2 = [[w.found.item(r, k).text() for k in range(4)] for r in range(w.found.rowCount())]
        mine2 = [r for r in rows2 if r[2] == f"127.0.0.1:{sonar_port}"]
        assert mine2 and mine2[0][3] == "connected"
        w.close()
    finally:
        done.set()
        t.join(5)
        close_sonar()
        d.cleanup()
