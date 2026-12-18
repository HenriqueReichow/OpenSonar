"""Live driver for sonars that record .oculus files (docs/OCULUS_LIVE.md).

- Discovery: the sonar broadcasts a status message to UDP 52102 about once a second.
- Data: one TCP connection to port 52100. We send a fire message with the settings; the sonar then
  pings by itself at the chosen rate and sends every ping back on the same connection (the same ping
  message the .oculus files hold, formats/oculus.py). A new fire message changes the settings.
- Messages: 16-byte little-endian header (0x4F53, source, destination, id, version, payload size, spare).

Not yet run against a real sonar: checked with tools/oculus_emulator.py.
"""
import collections
import socket
import struct
import threading
import time

import numpy as np

from .formats import oculus
from .frame import Frame
from .son import OpenSonarError

STATUS_PORT = 52102
DATA_PORT = 52100
RECONNECT_DELAY = 1.0                        # s between reconnection attempts
DATA_TIMEOUT = 3.0                           # s without a message while pinging = connection lost
QUEUE = 30                                   # frames kept while nobody reads them
MAX_MESSAGE = 16 << 20

HEADER = struct.Struct("<5HIH")              # id, source, destination, message id, version, payload size, spare
FIRE_MESSAGE, FIRE_VERSION = 0x15, 2
# fire settings after the header: mode, ping rate, network speed, gamma, flags, range, gain %,
# sound speed (0 = the sonar works it out), salinity (ppt), extended flags, 32 reserved bytes
FIRE = struct.Struct("<5B4dI32x")
FLAG_RANGE_IN_METRES, FLAG_SIMPLE_PING = 0x01, 0x08       # 8-bit images, no gain per row
STATUS_SIZE = 142
MODES = {"low": 1, "high": 2}                # the two frequencies of a dual-frequency head
PING_RATES = {"normal": 0, "high": 1, "highest": 2, "low": 3, "lowest": 4, "standby": 5}
SALINITY = {"freshwater": 0.0, "saltwater": 35.0}
GAIN = (0.0, 100.0)                          # %
# part number → (model, maximum range in m at the low and the high frequency)
MODELS = {1041: ("M370s", 200, 200), 2418: ("MT370s", 200, 200), 1433: ("MD370s", 200, 200),
          1032: ("M750d", 120, 40), 2419: ("MT750d", 120, 40), 1434: ("MD750d", 120, 40),
          1042: ("M1200d", 40, 10), 2420: ("MT1200d", 40, 10), 1435: ("MD1200d", 40, 10),
          2203: ("M3000d", 30, 5), 2599: ("MT3000d", 30, 5)}
DEFAULT_MAX_RANGE = 120.0
MIN_RANGE = 0.1


class OculusNetError(OpenSonarError):
    pass


class NoFrame(OculusNetError):
    """No frame arrived within the timeout."""


def header(msg_id, version, payload_size):
    return HEADER.pack(oculus.MESSAGE_ID, 0, 0, msg_id, version, payload_size, 0)


def fire_message(s):
    """Fire message (version 2) for the settings dict `s` (mode, ping_rate, range, gain, sound_speed,
    salinity, gamma)."""
    body = FIRE.pack(MODES[s["mode"]], PING_RATES[s["ping_rate"]], 0xFF, int(s["gamma"]),
                     FLAG_RANGE_IN_METRES | FLAG_SIMPLE_PING, float(s["range"]), float(s["gain"]),
                     float(s["sound_speed"]), float(s["salinity"]), 0)
    return header(FIRE_MESSAGE, FIRE_VERSION, len(body)) + body


def read_fire(msg):
    """Settings dict of a fire message (the emulator and the tests)."""
    mode, rate, _, gamma, flags, rng, gain, c, salinity, _ = FIRE.unpack_from(msg, HEADER.size)
    return dict(mode={v: k for k, v in MODES.items()}.get(mode, mode),
                ping_rate={v: k for k, v in PING_RATES.items()}.get(rate, rate), gamma=gamma, flags=flags,
                range=rng, gain=gain, sound_speed=c, salinity=salinity)


def read_status(data):
    """Status broadcast → dict(serial, part_number, model, ip, connected_ip, temperature)."""
    if len(data) < STATUS_SIZE or struct.unpack_from("<H", data)[0] != oculus.MESSAGE_ID:
        raise OculusNetError("not a status message")
    serial, _, part = struct.unpack_from("<IHH", data, 16)
    ip, _, connected = struct.unpack_from("<3I", data, 52)
    temperature = struct.unpack_from("<d", data, 70)[0]
    model = MODELS.get(part, (f"Oculus part {part}",))[0]
    as_ip = lambda v: socket.inet_ntoa(struct.pack("<I", v))  # noqa: E731
    return dict(serial=serial, part_number=part, model=model, ip=as_ip(ip),
                connected_ip=as_ip(connected) if connected else None, temperature=temperature)


def status_message(serial, part, ip="0.0.0.0", connected_ip=None, temperature=20.0):
    """Status broadcast (the emulator and the tests)."""
    to_u32 = lambda a: struct.unpack("<I", socket.inet_aton(a))[0]  # noqa: E731
    msg = bytearray(header(0x01, 0, STATUS_SIZE - HEADER.size) + bytes(STATUS_SIZE - HEADER.size))
    struct.pack_into("<IHH", msg, 16, serial, 1, part)
    struct.pack_into("<3I", msg, 52, to_u32(ip), to_u32("255.255.255.0"),
                     to_u32(connected_ip) if connected_ip else 0)
    struct.pack_into("<d", msg, 70, temperature)
    return bytes(msg)


def discover(timeout=2.0, port=STATUS_PORT):
    """Sonars heard during `timeout` s: [dict(host, serial, model, part_number, busy, …)]."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if hasattr(socket, "SO_REUSEPORT"):
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        except OSError:
            pass
    s.bind(("", port))
    found, end = {}, time.monotonic() + max(0.0, float(timeout))
    try:
        while (left := end - time.monotonic()) > 0:
            s.settimeout(left)
            try:
                data, (host, _) = s.recvfrom(512)
            except socket.timeout:
                break
            try:
                st = read_status(data)
            except OculusNetError:
                continue
            found[host] = dict(host=host, busy=st["connected_ip"] is not None, **st)
    finally:
        s.close()
    return list(found.values())


class OculusNet:
    """Connection to one sonar: settings, automatic reconnection and the latest frames.

    A thread reads the pings for as long as it is open, whether or not anyone reads frames (the
    latest QUEUE are kept). When the connection drops, or nothing arrives for DATA_TIMEOUT s while
    pinging, it reconnects every RECONNECT_DELAY s and sends the current settings again.
    """

    def __init__(self, host, port=DATA_PORT, timeout=5.0, mode="high", ping_rate="normal", range=10.0,  # noqa: A002
                 gain=50.0, sound_speed=0.0, salinity=0.0, gamma=127, status_port=STATUS_PORT,
                 discovery_timeout=1.5):
        if host.count(":") == 1:
            host, p = host.rsplit(":", 1)
            port = int(p)
        self.host, self.port, self.timeout = host, port, timeout
        self.serial, self.part_number, self.model, self.max_ranges = 0, 0, "Oculus", None
        try:
            heard = [b for b in discover(discovery_timeout, status_port) if b["host"] == host] \
                if discovery_timeout else []
        except OSError:                                        # status port taken by another program
            heard = []
        if heard:
            b = heard[0]
            self.serial, self.part_number, self.model = b["serial"], b["part_number"], b["model"]
            self.max_ranges = MODELS.get(b["part_number"], (None, None, None))[1:]
        self.settings = dict(mode=mode, ping_rate=ping_rate, range=float(range), gain=float(gain),
                             sound_speed=float(sound_speed), salinity=float(salinity), gamma=int(gamma))
        self._check(self.settings)
        self.temperature = self.frequency = None
        self.frames_received, self.last_frame_time, self.reconnects = 0, None, 0
        self.connected_at, self.warning = time.time(), None
        self._frames = collections.deque(maxlen=QUEUE)
        self._new = threading.Condition()
        self._lock = threading.Lock()                         # one sender at a time
        self._closed = threading.Event()
        self._tcp = None
        try:
            self._open()
        except OSError as e:
            raise OculusNetError(f"cannot connect to the sonar at {host}:{port}: {e}") from None
        self._thread = threading.Thread(target=self._receive, daemon=True)
        self._thread.start()

    # --- settings ---
    def _check(self, s):
        if s["mode"] not in MODES:
            raise OculusNetError(f"mode must be one of {', '.join(MODES)} (got {s['mode']!r})")
        if s["ping_rate"] not in PING_RATES:
            raise OculusNetError(f"ping rate must be one of {', '.join(PING_RATES)} (got {s['ping_rate']!r})")

    def limits(self):
        """(minimum, maximum) range in m at the current frequency (the maximum of the model, when known)."""
        if self.max_ranges is None:
            return MIN_RANGE, DEFAULT_MAX_RANGE
        return MIN_RANGE, float(self.max_ranges[0 if self.settings["mode"] == "low" else 1])

    def _update(self, **changes):
        s = dict(self.settings, **changes)
        self._check(s)
        with self._lock:
            self.settings = s
            if self._tcp is None:
                raise OculusNetError("not connected")
            try:
                self._tcp.sendall(fire_message(s))
            except OSError as e:
                raise OculusNetError(f"cannot send the settings: {e}") from None

    def adjust_range(self, stop):
        lo, hi = self.limits()
        self._update(range=min(max(float(stop), lo), hi))

    def adjust_gain(self, gain):
        self._update(gain=min(max(float(gain), GAIN[0]), GAIN[1]))

    def adjust_mode(self, mode):
        """"low" or "high" frequency; the range is cut to the maximum of the new one."""
        self._update(mode=mode)
        self.adjust_range(self.settings["range"])

    def adjust_ping_rate(self, rate):
        self._update(ping_rate=rate)

    def adjust_sound_speed(self, speed):
        """m/s; 0 = the sonar works it out from its temperature and the salinity."""
        speed = float(speed)
        if speed and not 1400 <= speed <= 1600:
            raise OculusNetError(f"sound speed must be 1400–1600 m/s, or 0 for the sonar's own (got {speed})")
        self._update(sound_speed=speed)

    def adjust_salinity(self, salinity):
        """ppt (0 fresh, 35 sea) or "freshwater"/"saltwater"."""
        value = SALINITY.get(str(salinity).strip().lower(), salinity)
        try:
            value = float(value)
        except (TypeError, ValueError):
            value = -1.0
        if not 0 <= value <= 50:
            raise OculusNetError(f"salinity must be 0–50 ppt, freshwater or saltwater (got {salinity!r})")
        self._update(salinity=value)

    # --- connection ---
    def _open(self):
        """Connects and sends the settings (also on every reconnection)."""
        tcp = socket.create_connection((self.host, self.port), timeout=self.timeout)
        tcp.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        tcp.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        tcp.settimeout(DATA_TIMEOUT)
        with self._lock:
            old, self._tcp = self._tcp, tcp
            tcp.sendall(fire_message(self.settings))
        if old is not None:
            old.close()

    def _read(self, tcp, n):
        buf = bytearray(n)
        view, got = memoryview(buf), 0
        while got < n:
            try:
                k = tcp.recv_into(view[got:])
            except socket.timeout:
                if self.settings["ping_rate"] == "standby" or self._closed.is_set():
                    continue
                raise OSError(f"nothing from the sonar in {DATA_TIMEOUT:g} s") from None
            if not k:
                raise OSError("connection closed by the sonar")
            got += k
        return bytes(buf)

    def _receive(self):
        while not self._closed.is_set():
            tcp = self._tcp
            try:
                if tcp is None:
                    raise OSError("not connected")
                hdr = self._read(tcp, HEADER.size)
                oid, _, _, mid, ver, size, _ = HEADER.unpack(hdr)
                if oid != oculus.MESSAGE_ID or size > MAX_MESSAGE:
                    raise OSError(f"unexpected data from the sonar (id {oid:#x}, size {size})")
                msg = hdr + self._read(tcp, size)
            except (OSError, ValueError) as e:
                if self._closed.is_set():
                    return
                self._reconnect(e)
                continue
            if (mid, ver) != (oculus.PING_MESSAGE, oculus.PING_VERSION):
                continue                                       # other messages are not used
            try:
                frame = self._frame(msg)
            except oculus.OculusError:
                continue
            with self._new:
                self._frames.append(frame)
                self.frames_received += 1
                self.last_frame_time = time.time()
                self._new.notify_all()

    def _reconnect(self, error):
        self.warning = f"connection to the sonar lost ({error}); reconnecting"
        with self._lock:
            tcp, self._tcp = self._tcp, None
        if tcp is not None:
            tcp.close()
        while not self._closed.wait(RECONNECT_DELAY):
            try:
                self._open()
            except OSError:
                continue
            self.reconnects += 1
            self.warning = f"reconnected to the sonar at {time.strftime('%H:%M:%S')} " \
                           f"({self.reconnects} reconnection(s))"
            return

    def _frame(self, msg):
        h, angles, img = oculus.parse(msg)
        self.temperature, self.frequency = h["temperature"], h["frequency"]
        return Frame(number=h["ping_id"], timestamp=time.time(), intensity=img.copy(),
                     ranges=np.arange(h["n_ranges"]) * h["range_res"], beam_angles=angles,
                     sound_speed=h["sound_speed"], raw_header=msg)

    # --- frames ---
    def frame(self, timeout=None):
        """Oldest frame not read yet. timeout: s to wait (None = until one arrives); then NoFrame."""
        end = None if timeout is None else time.time() + timeout
        with self._new:
            while not self._frames:
                if self._closed.is_set():
                    raise OculusNetError("the connection is closed")
                left = None if end is None else end - time.time()
                if left is not None and left <= 0:
                    raise NoFrame(f"no ping from {self.host} in {timeout:g} s")
                self._new.wait(0.5 if left is None else min(left, 0.5))
            return self._frames.popleft()

    def wait_first(self, timeout):
        """Waits up to `timeout` s for the first frame (it brings the geometry); the frame or None."""
        end = time.time() + timeout
        with self._new:
            while not self._frames and not self._closed.is_set() and time.time() < end:
                self._new.wait(min(0.2, max(0.0, end - time.time())))
            return self._frames[0] if self._frames else None

    def nominal_frame(self):
        """An empty frame for the current range, until the first ping gives the real geometry."""
        n, beams = 500, 256
        return Frame(number=0, timestamp=time.time(), intensity=np.zeros((n, beams), np.uint8),
                     ranges=np.linspace(0.0, self.settings["range"], n, endpoint=False),
                     beam_angles=np.deg2rad(np.linspace(-65.0, 65.0, beams)), sound_speed=1500.0)

    def drop_queued(self):
        with self._new:
            self._frames.clear()

    def link_status(self):
        age = None if self.last_frame_time is None else time.time() - self.last_frame_time
        return {"frames": self.frames_received, "since_last_frame": age, "reconnects": self.reconnects,
                "connected_for": time.time() - self.connected_at, "warning": self.warning}

    def close(self):
        self._closed.set()
        with self._new:
            self._new.notify_all()
        with self._lock:
            tcp, self._tcp = self._tcp, None
        if tcp is not None:
            try:
                tcp.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            tcp.close()
        t = getattr(self, "_thread", None)
        if t is not None and t is not threading.current_thread():
            t.join(2)
