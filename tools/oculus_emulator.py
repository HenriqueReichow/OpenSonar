"""Emulated sonar for the .oculus live protocol (docs/OCULUS_LIVE.md).

- Status: broadcast every second to UDP `status_port` at `status_host` (says whether a client is connected).
- Data: TCP, one client at a time. Once a fire message arrives, pings are sent at its ping rate, with
  the range and the sound speed asked for; the settings received are kept in `settings` (all of them in
  `fires`). The images are the frames of a .oculus file (looping) or a synthetic target.
  `drop()` closes the current client, to test reconnection.

Usage: python tools/oculus_emulator.py [FILE.oculus] [--port 52100] [--status-host 255.255.255.255] [-v]
"""
import argparse
import os
import socket
import struct
import sys
import threading
import time

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
from opensonar.formats import oculus  # noqa: E402
from opensonar.oculus_net import (DATA_PORT, FIRE_MESSAGE, HEADER, STATUS_PORT, read_fire,  # noqa: E402
                                  status_message)

RATES = {"normal": 10.0, "high": 15.0, "highest": 40.0, "low": 5.0, "lowest": 2.0, "standby": 0.0}


def ping_message(img, bearings_deg, range_res, sound_speed, ping_id, fire=b""):
    """Version-2 ping message: 8-bit image (ranges, beams), bearings in degrees."""
    nr, nb = img.shape
    offset = oculus.BEARINGS + 2 * nb
    msg = bytearray(offset + nr * nb)
    msg[:len(fire)] = fire[:oculus.FIRE_SIZE]
    struct.pack_into("<5HI", msg, 0, oculus.MESSAGE_ID, 0, 0, oculus.PING_MESSAGE, oculus.PING_VERSION, len(msg) - 16)
    values = dict(ping_id=ping_id, frequency=1.2e6, temperature=21.5, sound_speed=sound_speed, range_res=range_res,
                  n_ranges=nr, n_beams=nb, image_offset=offset, image_size=nr * nb, message_size=len(msg))
    for off, (name, fmt) in oculus.PING_FIELDS.items():
        struct.pack_into("<" + fmt, msg, oculus.FIRE_SIZE + off, values.get(name, 0))
    struct.pack_into(f"<{nb}h", msg, oculus.BEARINGS, *np.rint(np.asarray(bearings_deg) * 100).astype(int))
    msg[offset:] = np.ascontiguousarray(img, np.uint8).tobytes()
    return bytes(msg)


class Emulator:
    def __init__(self, path=None, serial=1234, part_number=1032, verbose=False):
        self.serial, self.part_number, self.verbose = serial, part_number, verbose
        self.settings, self.fires, self.sent, self._fire = None, [], 0, b""
        self.tcp_port, self.connected = None, None
        self._conn, self._conn_lock, self._stop = None, threading.Lock(), threading.Event()
        if path:
            f = oculus.OculusFile(path)
            self.frames = [f.frame(i) for i in range(f.n_frames)]
            f.close()
        else:
            nr, nb = 400, 256
            img = np.random.default_rng(1).integers(0, 30, (nr, nb), dtype=np.uint8)
            img[200:210, 100:140] = 220                        # a target half way
            self.frames = [img]

    def log(self, *a):
        if self.verbose:
            print(*a, flush=True)

    def serve_tcp(self, port=DATA_PORT, host="0.0.0.0"):
        srv = socket.socket()
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((host, port))
        srv.listen(2)
        srv.settimeout(0.2)
        self.tcp_port = srv.getsockname()[1]
        while not self._stop.is_set():
            try:
                conn, addr = srv.accept()
            except socket.timeout:
                continue
            with self._conn_lock:
                if self._conn is not None:                     # one client at a time
                    conn.close()
                    continue
                self._conn, self.connected = conn, addr[0]
            threading.Thread(target=self._client, args=(conn,), daemon=True).start()
        srv.close()

    def _client(self, conn):
        threading.Thread(target=self._stream, args=(conn,), daemon=True).start()
        try:
            while not self._stop.is_set():
                hdr = conn.recv(HEADER.size, socket.MSG_WAITALL)
                if len(hdr) < HEADER.size:
                    break
                _, _, _, mid, _, size, _ = HEADER.unpack(hdr)
                body = conn.recv(size, socket.MSG_WAITALL) if size else b""
                if mid == FIRE_MESSAGE:
                    self.settings = read_fire(hdr + body)
                    self.fires.append(self.settings)
                    self._fire = hdr + body
                    self.log("fire", self.settings)
        except OSError:
            pass
        with self._conn_lock:
            if self._conn is conn:
                self._conn, self.connected = None, None
        conn.close()

    def _stream(self, conn):
        k = 0
        while not self._stop.is_set() and self._conn is conn:
            s = self.settings
            rate = RATES.get(s["ping_rate"], 10.0) if s else 0.0
            if not rate:
                time.sleep(0.05)
                continue
            fr = self.frames[k % len(self.frames)]
            img = fr if isinstance(fr, np.ndarray) else fr.intensity
            bearings = np.linspace(-65, 65, img.shape[1]) if isinstance(fr, np.ndarray) \
                else np.rad2deg(fr.beam_angles)
            c = s["sound_speed"] or (1500.0 if s["salinity"] < 10 else 1530.0)
            msg = ping_message(img, bearings, s["range"] / img.shape[0], c, k + 1, self._fire)
            try:
                conn.sendall(msg)
            except OSError:
                return
            k += 1
            self.sent += 1
            time.sleep(1.0 / rate)

    def drop(self):
        with self._conn_lock:
            conn = self._conn
        if conn is not None:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def serve_status(self, host="255.255.255.255", port=STATUS_PORT, period=1.0):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        while not self._stop.is_set():
            s.sendto(status_message(self.serial, self.part_number, connected_ip=self.connected), (host, port))
            self._stop.wait(period)
        s.close()

    def stop(self):
        self._stop.set()
        self.drop()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("file", nargs="?", help=".oculus file to replay (default: a synthetic target)")
    ap.add_argument("--port", type=int, default=DATA_PORT)
    ap.add_argument("--status-host", default="255.255.255.255")
    ap.add_argument("--status-port", type=int, default=STATUS_PORT)
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args(argv)
    emu = Emulator(a.file, verbose=a.verbose)
    threading.Thread(target=emu.serve_status, args=(a.status_host, a.status_port), daemon=True).start()
    print(f"emulated .oculus sonar (serial {emu.serial}) on TCP {a.port}", flush=True)
    try:
        emu.serve_tcp(a.port)
    except KeyboardInterrupt:
        emu.stop()


if __name__ == "__main__":
    main()
