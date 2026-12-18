"""Native network driver for P900 and M900 sonars (protocol in docs/PROTOCOL.md).

Speaks the protocol directly, multicast discovery, TCP 1149, configuration
(<Sonar>), range/gain/TVG adjustments and pings. Pings become the same `Ping` the .son reader
produces, so `opensonar.image` renders them unchanged.

    with NetSonar("192.168.1.45") as s:
        s.adjust_range(0, 1.0, 20.0)
        img, geo = image.xy(s.heads[0], s.ping(0))
"""
from concurrent.futures import ThreadPoolExecutor
import ctypes
from dataclasses import dataclass, field
import ipaddress
import select
import socket
import struct
import sys
import threading
import time
import xml.etree.ElementTree as ET

import numpy as np

from .son import HeadConfig, OpenSonarError, Ping, Transducer

PORT = 1149
DISCOVERY_GROUP = "224.192.45.34"
MAX_MESSAGE_SIZE = 64 * 1024 * 1024

# message types (PROTOCOL.md §3.3)
ECHO_REQ, ECHO_RES, SETTINGS_REQ, SETTINGS_UPDATE = 1, 2, 3, 4
DISCOVERY_REQ, DISCOVERY_RES, SETTINGS_COMMIT, TIME_REQ, TIME_RES = 5, 6, 7, 8, 9
STATUS_REQ, STATUS_RES, PING_REQ, PING_RES = 0x10, 0x11, 0x30, 0x31
ENABLE_TRIGGER, DISABLE_TRIGGER, ENABLE_TRIGGER_OUTPUT = 0x20, 0x21, 0x22

MASK_ALL = 0x2F              # sonar attributes, heads, pulse, normalization, network
MASK_NETWORK = 0x20          # network configuration only (<network>)
ALL_HEADS = 0xFF
PING_FLAGS = 0x21            # ping request flags (PROTOCOL.md §4.3)
COMMIT_SAVE = 0              # SettingsCommit mode: persist current settings to non-volatile memory
COMMIT_FACTORY = 2           # SettingsCommit mode: revert all user settings to factory defaults (192.168.1.45)

ORIENTATION = {"RIGHT": 0, "LEFT": 1, "RIGHTALT": 0x10, "LEFTALT": 0x11}

# Fluid types (bvt_head.h BVTFluidType) and their nominal sound speeds (m/s)
FLUID_SALTWATER, FLUID_FRESHWATER, FLUID_OTHER = 0, 1, 2
FLUID_SOUND_SPEED = {
    FLUID_SALTWATER: 1540, "saltwater": 1540, "salt": 1540,
    FLUID_FRESHWATER: 1480, "freshwater": 1480, "fresh": 1480,
}

# Hardware trigger output events (bvt_sonar.h BVTTriggerOutputEvent)
TRIGGER_START_TX, TRIGGER_END_TX, TRIGGER_END_ACQ = 0, 1, 2
TRIGGER_EVENTS = {
    0: 0, "start_tx": 0, "start_of_transmit": 0,
    1: 1, "end_tx": 1, "end_of_transmit": 1,
    2: 2, "end_acq": 2, "end_of_acquisition": 2,
}
TRIGGER_EVENT_NAMES = {0: "start_tx", 1: "end_tx", 2: "end_acq"}
MAX_TRIGGER_DELAY_MS = 100


class NetError(OpenSonarError):
    pass


@dataclass
class HardwareTriggerStatus:
    """External hardware trigger state reported in <Status><hw_trig>."""
    enabled: bool = False
    direction: str = "input"         # "input" or "output"
    delay_ms: int = 0                # input trigger delay (0..100 ms)
    output_event: int = 0            # 0=start_tx, 1=end_tx, 2=end_acq

    def to_dict(self):
        return {
            "enabled": bool(self.enabled),
            "direction": self.direction,
            "delay_ms": int(self.delay_ms),
            "output_event": int(self.output_event),
            "output_event_name": TRIGGER_EVENT_NAMES.get(int(self.output_event), str(self.output_event)),
        }


@dataclass
class SonarStatus:
    """Telemetry returned by StatusRequest (0x0010) / StatusResponse (0x0011)."""
    temperature: float | None = None
    trigger: HardwareTriggerStatus | None = None
    attributes: dict = field(default_factory=dict)

    def to_dict(self):
        return {
            "temperature": None if self.temperature is None else float(self.temperature),
            "trigger": None if self.trigger is None else self.trigger.to_dict(),
            "attributes": dict(self.attributes),
        }


def status_from_xml(el):
    """<Status> → SonarStatus (parses <temp internal="…"/>, <hw_trig enabled="…">, and fallback @temp)."""
    if el.tag != "Status":
        raise NetError(f"expected <Status>, got <{el.tag}>")
    temp = None
    temp_el = next((c for c in el if c.tag.lower() == "temp"), None)
    if temp_el is not None and temp_el.get("internal") is not None:
        temp = float(temp_el.get("internal"))
    elif el.get("temp") is not None:
        temp = float(el.get("temp"))
    elif el.get("Temperature") is not None:
        temp = float(el.get("Temperature"))
    trig = None
    trig_el = next((c for c in el if c.tag.lower() == "hw_trig"), None)
    if trig_el is not None:
        en_raw = (trig_el.get("enabled") or "0").strip().lower()
        enabled = en_raw in ("1", "true", "yes")
        direction, delay_ms, out_ev = "input", 0, 0
        for child in trig_el:
            tag = child.tag.lower()
            if tag == "input":
                direction = "input"
                delay_ms = _i(child, "delay", 0)
            elif tag == "output":
                direction = "output"
                out_ev = _i(child, "event", 0)
        trig = HardwareTriggerStatus(enabled=enabled, direction=direction, delay_ms=delay_ms, output_event=out_ev)
    return SonarStatus(temperature=temp, trigger=trig, attributes=dict(el.attrib))


@dataclass
class NetworkSettings:
    """Sonar IPv4 network configuration (<network> in PROTOCOL.md §5).

    Changes committed to the sonar take effect on its next power cycle (leave power off >= 10 s).
    """
    ip: str = ""
    mask: str = "255.255.255.0"
    gateway: str = ""
    dhcp_client: bool = False
    dhcp_server: bool = False
    multicast: str = ""
    multicast_port: int = 0

    def to_dict(self):
        return {
            "ip": self.ip,
            "mask": self.mask,
            "gateway": self.gateway,
            "dhcp_client": bool(self.dhcp_client),
            "dhcp_server": bool(self.dhcp_server),
            "multicast": self.multicast,
            "multicast_port": int(self.multicast_port),
        }

    @classmethod
    def from_dict(cls, d):
        return cls(
            ip=str(d.get("ip", "") or ""),
            mask=str(d.get("mask", "255.255.255.0") or "255.255.255.0"),
            gateway=str(d.get("gateway", "") or ""),
            dhcp_client=bool(d.get("dhcp_client", False)),
            dhcp_server=bool(d.get("dhcp_server", False)),
            multicast=str(d.get("multicast", "") or ""),
            multicast_port=int(d.get("multicast_port", 0) or 0),
        )


def _bool_attr(el, name, default=False):
    if el is None:
        return default
    v = el.get(name)
    if v is None:
        return default
    return v.strip().lower() in ("true", "1", "yes")


def network_from_xml(sonar):
    """<Sonar>/<network> → NetworkSettings, or None if the element is absent."""
    net_el = sonar.find("network")
    if net_el is None:
        return None
    ipv4 = net_el.find("ipv4")
    mc = net_el.find("multicast")
    return NetworkSettings(
        ip=(ipv4.get("addr") or "") if ipv4 is not None else "",
        mask=(ipv4.get("mask") or "255.255.255.0") if ipv4 is not None else "255.255.255.0",
        gateway=(ipv4.get("gateway") or "") if ipv4 is not None else "",
        dhcp_client=_bool_attr(net_el.find("dhcpclient"), "enabled", False),
        dhcp_server=_bool_attr(net_el.find("dhcpserver"), "enabled", False),
        multicast=(mc.get("addr") or "") if mc is not None else "",
        multicast_port=_i(mc, "port", 0) if mc is not None else 0,
    )


def validate_network_settings(ns):
    """Validates IPv4 fields before sending a persistent network update to the sonar."""
    if ns.dhcp_client and ns.dhcp_server:
        raise ValueError("DHCP server cannot be enabled when DHCP client mode is selected")
    if not ns.dhcp_client:
        try:
            addr = ipaddress.IPv4Address(ns.ip.strip())
        except ValueError:
            raise ValueError(f"invalid IPv4 address: {ns.ip!r}") from None
        if addr.is_unspecified or addr.is_multicast or addr.is_loopback or str(addr) == "255.255.255.255":
            raise ValueError(f"unusable static IPv4 address: {addr}")
        try:
            net_obj = ipaddress.IPv4Network(f"0.0.0.0/{ns.mask.strip()}", strict=False)
            if str(net_obj.netmask) != ns.mask.strip() or net_obj.prefixlen in (0, 32):
                raise ValueError
        except ValueError:
            raise ValueError(f"invalid IPv4 subnet mask: {ns.mask!r}") from None
        if ns.gateway.strip():
            try:
                gw = ipaddress.IPv4Address(ns.gateway.strip())
            except ValueError:
                raise ValueError(f"invalid IPv4 gateway: {ns.gateway!r}") from None
            if gw.is_multicast or gw.is_loopback:
                raise ValueError(f"unusable IPv4 gateway: {gw}")
    if ns.multicast.strip():
        try:
            mc = ipaddress.IPv4Address(ns.multicast.strip())
        except ValueError:
            raise ValueError(f"invalid IPv4 multicast address: {ns.multicast!r}") from None
        if not mc.is_multicast and not mc.is_unspecified:
            raise ValueError(f"not a multicast IPv4 address: {mc}")


def network_to_xml(ns):
    """NetworkSettings → <Sonar><network>…</network></Sonar> matching the official SDK wire format."""
    validate_network_settings(ns)
    sonar = ET.Element("Sonar")
    net_el = ET.SubElement(sonar, "network")
    if ns.dhcp_client:
        ET.SubElement(net_el, "dhcpclient", enabled="true")
    else:
        ET.SubElement(net_el, "ipv4", addr=ns.ip.strip(), mask=ns.mask.strip(), gateway=ns.gateway.strip())
        ET.SubElement(net_el, "dhcpserver", enabled="true" if ns.dhcp_server else "false")
        ET.SubElement(net_el, "dhcpclient", enabled="false")
        if ns.multicast.strip():
            ET.SubElement(net_el, "multicast", addr=ns.multicast.strip(), port=str(int(ns.multicast_port)))
    return sonar


# ---------------------------------------------------------------- messages (§3)

def blob(b):
    return struct.pack(">I", len(b)) + b


def message(kind, body=b"", ident=0):
    """14-byte header: total size, version 1, type, reserved, ID."""
    return struct.pack(">IHHHI", 14 + len(body), 1, kind, 0, ident) + body


def xml_message(kind, element, attachments=(), ident=0):
    """Every XML message has a <message> root (§3.4)."""
    root = ET.Element("message")
    root.append(element)
    return message(kind, blob(ET.tostring(root, encoding="utf-8")) + b"".join(blob(a) for a in attachments), ident)


def read_header(b):
    """→ (size, version, type, ID)."""
    size, version, kind, _res, ident = struct.unpack_from(">IHHHI", b)
    return size, version, kind, ident


def read_xml(body):
    """XML message body → (element inside <message>, [attachments])."""
    n = struct.unpack_from(">I", body)[0]
    root = ET.fromstring(body[4:4 + n])
    attachments, pos = [], 4 + n
    while pos + 4 <= len(body):
        m = struct.unpack_from(">I", body, pos)[0]
        attachments.append(body[pos + 4:pos + 4 + m])
        pos += 4 + m
    elem = root[0] if root.tag == "message" and len(root) else root
    return elem, attachments


def udp_envelope(counter, msg):
    """8-byte envelope of the plain UDP messages (§3.2)."""
    return struct.pack(">IHH", counter, 0, 1) + msg


# ---------------------------------------------------------------- 5/7-bit delta codec (§7)

def decompress(words, n):
    """Decodes the delta codec into n u16 samples (missing → 0x800; extra → cut)."""
    if n < 0:
        raise NetError(f"negative sample count: {n}")
    w = np.asarray(words, np.uint16)
    if w.size == 0:
        return np.full(n, 0x800, np.uint16)
    is_delta = (w & 0x8000) != 0
    m = (w >> 12) & 7
    is_hdr = (~is_delta) & ((m == 4) | (m == 6))
    is_lit = (~is_delta) & (~is_hdr)
    last_hdr = np.maximum.accumulate(np.where(is_hdr, np.arange(w.size, dtype=np.int64), -1))
    bad = is_delta & (last_hdr < 0)
    if np.any(bad):
        j = int(np.flatnonzero(bad)[0])
        raise NetError(f"delta word {int(w[j]):#06x} without a mode")
    hw = w[np.maximum(last_hdr, 0)]
    hm = (hw >> 12) & 7
    is_5 = is_delta & (hm == 4)
    is_7 = is_delta & (hm == 6)
    base = (hw & np.uint16(0x1FFF)) * np.uint16(2)
    cnt = is_lit.astype(np.int64) + is_5.astype(np.int64) * 3 + is_7.astype(np.int64) * 2
    end = np.cumsum(cnt)
    k = int(end[-1])
    pos = end - cnt
    out = np.empty(k, np.uint16)
    if np.any(is_lit):
        out[pos[is_lit]] = w[is_lit]
    if np.any(is_5):
        p5, w5, b5 = pos[is_5], w[is_5], base[is_5]
        out[p5] = b5 + (w5 & np.uint16(31))
        out[p5 + 1] = b5 + ((w5 >> np.uint16(5)) & np.uint16(31))
        out[p5 + 2] = b5 + ((w5 >> np.uint16(10)) & np.uint16(31))
    if np.any(is_7):
        p7, w7, b7 = pos[is_7], w[is_7], base[is_7]
        out[p7] = b7 + (w7 & np.uint16(0x7F))
        out[p7 + 1] = b7 + ((w7 >> np.uint16(8)) & np.uint16(0x7F))
    s = out[:min(k, n)]
    return s if k >= n else np.concatenate([s, np.full(n - k, 0x800, np.uint16)])


def compress(samples):
    """Encodes 12-bit samples in the same format (used by the emulator and the tests)."""
    a = np.asarray(samples, np.int64)
    out, i, n = [], 0, len(a)
    mode = base = None
    while i < n:
        done = False
        for bits, k, code in ((5, 3, 0x4000), (7, 2, 0x6000)):
            block = a[i:i + k]
            if len(block) < k:
                continue
            lim = 1 << bits
            b = int(block.min()) // 2 * 2
            if (block - b).max() >= lim:
                continue
            if mode != bits or (block - base).min() < 0 or (block - base).max() >= lim:
                mode, base = bits, b
                out.append(code | base // 2)
            d = (block - base).tolist()
            out.append(0x8000 | d[0] | d[1] << (5 if bits == 5 else 8) | (d[2] << 10 if bits == 5 else 0))
            i += k
            done = True
            break
        if not done:
            v = int(a[i])
            if v >= 0x8000 or (v >> 12) & 7 in (4, 6):
                raise ValueError(f"sample {v:#x} does not fit as a literal")
            out.append(v)
            i += 1
    return np.array(out, np.uint16)


# ---------------------------------------------------------------- configuration XML (§5)

def _f(el, name, default=0.0):
    v = el.get(name)
    return float(v) if v is not None else default


def _i(el, name, default=0):
    v = el.get(name)
    return int(float(v)) if v is not None else default


def _f32_attachment(attachments, el, expected=None):
    k = el.get("Attachment")
    if k is None or int(k) >= len(attachments):
        raise NetError(f"<{el.tag}> without an attachment")
    v = np.frombuffer(attachments[int(k)], ">f4").astype(np.float32)
    if expected is not None and v.size != expected:
        raise NetError(f"<{el.tag}>: expected {expected} values, got {v.size}")
    return v


def head_from_xml(head, attachments):
    """<Head> → HeadConfig, with the same fields the .son reader fills (mapping in §5)."""
    st = head.find("Settings")
    st = st if st is not None else ET.Element("Settings")
    name = head.findtext("Name") or head.get("Name") or f"Head {head.get('id')}"
    pulse = head.find("Pulse")
    if pulse is None:
        raise NetError(f"head {head.get('id')} without <Pulse>")
    p = _f32_attachment(attachments, pulse, 2 * _i(pulse, "Samples"))
    norm = head.find("Normalization")
    normalization = _f32_attachment(attachments, norm, _i(norm, "Len")) if norm is not None else np.ones(128, np.float32)
    raw = {
        "u16_a": _i(head, "HeadType"), "u32_a": _i(head, "RxSampFreq"), "u32_b": _i(head, "TxSampFreq"),
        "f_a": np.float32(_f(head, "ElementSpacing")), "u32_d": _i(pulse, "StartFreq"),
        "u32_e": _i(pulse, "StopFreq"), "f_g": np.float32(_f(pulse, "TBW")),
        "u16_bcdef": [_i(head, "MatchedFilterEnable"), _i(head, "Points"), _i(head, "WindowPoints"), 0, 0],
    }
    cfg = HeadConfig(name, _f(head, "MinRange"), _f(head, "MaxRange"), _f(st, "Gain"), _f(st, "TVG"),
                     _i(head, "CenterFreq"), _i(st, "SoundSpeed", 1500),
                     (p[0::2] + 1j * p[1::2]).astype(np.complex64), normalization, raw)
    cfg.window_start = _f(st, "WindowStart", cfg.range_min)
    cfg.window_stop = _f(st, "WindowStop", cfg.range_max)
    cfg.ping_interval = _i(st, "PingInterval", 0)
    for t in head.findall("Transducer"):
        tr = Transducer(_i(t, "id"), _i(t, "HighFreq"), _i(t, "LowFreq"),
                        ORIENTATION.get((t.get("Orientation") or "RIGHT").upper(), 0))
        mo = t.find("MountingOrientation")
        if mo is None:
            mo = next((x for x in t if x.tag.lower() == "mountingorientation"), None)
        if mo is not None:
            tr.position = tuple(_f(mo, k) for k in ("X_Offset", "Y_Offset", "Z_Offset"))
            tr.rotation = tuple(_f(mo, k) for k in ("X_Rotation", "Y_Rotation", "Z_Rotation"))
            tr.oriented = True
        cfg.transducers.append(tr)
    cfg.transducers.sort(key=lambda t: t.index)
    return cfg


# ---------------------------------------------------------------- PingResponse (§6)

def _samples(attachments, k, little, n, compressed):
    b = attachments[int(k)]
    v = np.frombuffer(b, "<u2" if little else ">u2").astype(np.uint16)
    return decompress(v, n) if compressed else v


def ping_from_xml(el, attachments, head, clock_offset=0.0):
    """<Ping> → Ping (I channels in `signals`, Q in `signals_q`, in the head's transducer order)."""
    data = el.find("Data")
    if data is None:
        raise NetError("ping without <Data>")
    n = _i(data, "Samples")
    channels = {}
    for t in data.findall("Transducer"):
        little = (t.get("ByteOrder") or "").upper() == "LITTLE"
        i = q = None
        if t.get("AttachmentCompressed") is not None:
            i = _samples(attachments, t.get("AttachmentCompressed"), little, n, True)
        elif t.get("I_AttachmentCompressed") is not None:
            i = _samples(attachments, t.get("I_AttachmentCompressed"), little, n, True)
            q = _samples(attachments, t.get("Q_AttachmentCompressed"), little, n, True)
        elif t.get("Attachment") is not None:
            i = _samples(attachments, t.get("Attachment"), little, n, False)
        elif t.get("I_Attachment") is not None:
            i = _samples(attachments, t.get("I_Attachment"), little, n, False)
            q = _samples(attachments, t.get("Q_Attachment"), little, n, False)
        channels[_i(t, "ID")] = (i, q if q is not None else np.zeros(0, np.uint16))
    empty = (np.zeros(0, np.uint16), np.zeros(0, np.uint16))
    order = [channels.get(t.index, empty) for t in head.transducers] if head.transducers else list(channels.values())
    ts = round(_f(el, "Timestamp") - clock_offset, 3)       # rounded to ms (§6)
    r_start = (_f(el, "WindowStart") if el.get("WindowStart") is not None
               else getattr(head, "window_start", head.range_min))
    if el.get("WindowStop") is not None:
        r_stop = _f(el, "WindowStop")
    else:
        rx_fs = head.raw.get("u32_a", 0)
        r_stop = (r_start + n * head.sound_speed / (2.0 * rx_fs)
                  if n > 0 and rx_fs > 0 else getattr(head, "window_stop", head.range_max))
    return Ping(_i(el, "Number"), ts, -time.timezone, r_start, r_stop,
                [c[0] for c in order], [c[1] for c in order], pad_to_window=False)


# ---------------------------------------------------------------- discovery (§8)

BLUEVIEW_OUI = "00:0c:c6:"


def _getifaddrs_ipv4_ifaces():
    """Enumerates all AF_INET (ip, netmask) pairs (including secondary IPs) via libc getifaddrs."""
    if sys.platform not in ("linux", "darwin"):
        return []
    libc_name = "libc.so.6" if sys.platform == "linux" else "libc.dylib"
    libc = ctypes.CDLL(libc_name, use_errno=True)

    class _Sockaddr(ctypes.Structure):
        _fields_ = [("sa_len", ctypes.c_uint8), ("sa_family", ctypes.c_uint8), ("sa_data", ctypes.c_ubyte * 14)] \
            if sys.platform == "darwin" else [("sa_family", ctypes.c_uint16), ("sa_data", ctypes.c_ubyte * 14)]

    class _Ifaddrs(ctypes.Structure):
        pass

    _Ifaddrs._fields_ = [
        ("ifa_next", ctypes.POINTER(_Ifaddrs)),
        ("ifa_name", ctypes.c_char_p),
        ("ifa_flags", ctypes.c_uint),
        ("ifa_addr", ctypes.POINTER(_Sockaddr)),
        ("ifa_netmask", ctypes.POINTER(_Sockaddr)),
    ]
    libc.getifaddrs.argtypes = [ctypes.POINTER(ctypes.POINTER(_Ifaddrs))]
    libc.freeifaddrs.argtypes = [ctypes.POINTER(_Ifaddrs)]
    head = ctypes.POINTER(_Ifaddrs)()
    if libc.getifaddrs(ctypes.byref(head)) != 0:
        return []
    out = {}
    try:
        cur = head
        while cur:
            ifa = cur.contents
            if ifa.ifa_addr and ifa.ifa_addr.contents.sa_family == socket.AF_INET:
                ip = socket.inet_ntoa(bytes(ifa.ifa_addr.contents.sa_data[2:6]))
                mask = "255.255.255.0"
                if ifa.ifa_netmask and ifa.ifa_netmask.contents.sa_family == socket.AF_INET:
                    mask = socket.inet_ntoa(bytes(ifa.ifa_netmask.contents.sa_data[2:6]))
                out[ip] = mask
            cur = ifa.ifa_next
    finally:
        libc.freeifaddrs(head)
    return sorted(out.items())


def _getifaddrs_ipv4():
    """Enumerates all AF_INET addresses (including secondary IPs) via libc getifaddrs on Linux/macOS."""
    return {ip for ip, _ in _getifaddrs_ipv4_ifaces()}


def _local_ifaces():
    """Returns [(ip, netmask), ...] for every local IPv4 address."""
    ifaces = dict(_getifaddrs_ipv4_ifaces()) if sys.platform in ("linux", "darwin") else {}
    if not ifaces:
        for ip in _local_ips():
            ifaces[ip] = "255.0.0.0" if ip.startswith("127.") else "255.255.255.0"
    ifaces.setdefault("127.0.0.1", "255.0.0.0")
    return sorted(ifaces.items())


def _local_ips():
    ips = {"127.0.0.1"}
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 1))      # sends nothing; only picks the outgoing interface
            ips.add(s.getsockname()[0])
    except OSError:
        pass
    try:
        ips.update(_getifaddrs_ipv4())
    except OSError:
        try:
            import fcntl
            siocgifaddr = 0xC0206921 if sys.platform == "darwin" else 0x8915
            for _, name in socket.if_nameindex():
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                    try:
                        r = fcntl.ioctl(s.fileno(), siocgifaddr, struct.pack("256s", name[:15].encode()))
                        ips.add(socket.inet_ntoa(r[20:24]))
                    except OSError:
                        pass
        except (ImportError, AttributeError, OSError):
            pass
    return sorted(ips)


def _arp_blueview_ips(arp_path="/proc/net/arp"):
    """Reads Linux /proc/net/arp for complete entries matching Teledyne BlueView OUI 00:0c:c6."""
    ips = []
    try:
        with open(arp_path, encoding="utf-8", errors="ignore") as f:
            next(f, None)   # header
            for line in f:
                parts = line.split()
                if len(parts) < 4:
                    continue
                ip, _hw_type, flags, mac = parts[0], parts[1], parts[2], parts[3].lower()
                if flags == "0x0" or not mac.startswith(BLUEVIEW_OUI):
                    continue
                try:
                    ipaddress.IPv4Address(ip)
                    ips.append(ip)
                except ValueError:
                    pass
    except OSError:
        pass
    return ips


def _parse_hint(hint, default_port=PORT):
    text = str(hint or "").strip()
    if not text:
        return None
    p = default_port
    if text.count(":") == 1:
        text, p_str = text.rsplit(":", 1)
        if not p_str.isdigit():
            return None
        p = int(p_str)
    try:
        addr = ipaddress.IPv4Address(text)
    except ValueError:
        return None
    if addr.is_unspecified or addr.is_multicast:
        return None
    return str(addr), p


def _local_candidates(ifaces, hints=(), port=PORT, arp_path="/proc/net/arp"):
    """Collects local candidate (host, port, bind_ip) triples for unicast UDP + TCP fallback.

    Includes:
    - factory-default .45 on every active local private /24 subnet (e.g. 192.168.1.45, 192.168.2.45)
    - any BlueView OUI (00:0c:c6) neighbor in /proc/net/arp on a local subnet
    - explicit caller hints (e.g. GUI's last IP)
    """
    local_ips = {ip for ip, _ in ifaces}
    nets = []
    for ip, mask in ifaces:
        try:
            addr = ipaddress.IPv4Address(ip)
            net_obj = ipaddress.IPv4Network(f"{ip}/{mask}", strict=False)
        except ValueError:
            continue
        if not addr.is_loopback:
            nets.append((ip, net_obj))

    def bind_for(host_ip):
        addr = ipaddress.IPv4Address(host_ip)
        if addr.is_loopback:
            return None
        for lip, nobj in nets:
            if addr in nobj:
                return lip
        return None

    seen = {}
    # 1. Explicit hints
    for h in hints or ():
        parsed = _parse_hint(h, port)
        if parsed is None:
            continue
        hip, hp = parsed
        if hip in local_ips and not ipaddress.IPv4Address(hip).is_loopback:
            continue
        seen.setdefault((hip, hp), bind_for(hip))

    # 2. Automatic local-subnet candidates only on the default sonar port
    if port == PORT:
        for lip, nobj in nets:
            if nobj.prefixlen == 24 and ipaddress.IPv4Address(lip).is_private:
                cand = str(nobj.network_address + 45)
                if cand != lip:
                    seen.setdefault((cand, port), lip)
        for aip in _arp_blueview_ips(arp_path):
            bip = bind_for(aip)
            if bip is not None and aip != bip:
                seen.setdefault((aip, port), bip)

    return [(hip, hp, bip) for (hip, hp), bip in seen.items()]


def _tcp_probe_one(host, port, bind_ip, timeout):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        if bind_ip is not None:
            s.bind((bind_ip, 0))
        if s.connect_ex((host, port)) == 0:
            return (host, port)
    except OSError:
        pass
    finally:
        s.close()
    return None


def _tcp_probe_candidates(candidates, timeout=0.45):
    if not candidates:
        return []
    hits = []
    with ThreadPoolExecutor(max_workers=min(len(candidates), 12)) as pool:
        futs = [pool.submit(_tcp_probe_one, h, p, b, timeout) for h, p, b in candidates]
        for fut in futs:
            res = fut.result()
            if res is not None:
                hits.append(res)
    return hits


def discover(timeout=2.0, port=PORT, hints=(), tcp_fallback=True, retry_interval=0.45):
    """Discovers P900/M900 sonars on all local interfaces → list of dicts (Host, Port, UUID…).

    Resends DiscoveryRequest bursts every `retry_interval` s via multicast (224.192.45.34),
    directed subnet broadcast, and unicast to local candidate IPs (.45 on active /24s, BlueView
    ARP neighbors, and `hints`). If `tcp_fallback` is True, candidates that did not answer UDP
    receive a fast parallel TCP port check bound to their local interface.
    """
    ifaces = _local_ifaces()
    candidates = _local_candidates(ifaces, hints=hints, port=port)
    found, seen_endpoints, sock_targets = {}, set(), []
    socks = []
    try:
        for ip, mask in ifaces:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ip))
                s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 4)
                try:
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                except OSError:
                    pass
                s.bind((ip, 0))
                s.setblocking(False)
                targets = [(DISCOVERY_GROUP, port)]
                try:
                    addr = ipaddress.IPv4Address(ip)
                    if not addr.is_loopback:
                        net_obj = ipaddress.IPv4Network(f"{ip}/{mask}", strict=False)
                        if net_obj.prefixlen < 31:
                            targets.append((str(net_obj.broadcast_address), port))
                except ValueError:
                    pass
                for hip, hp, bip in candidates:
                    if bip == ip or (bip is None and ip == "127.0.0.1" and hip.startswith("127.")):
                        targets.append((hip, hp))
                socks.append(s)
                sock_targets.append((s, list(dict.fromkeys(targets))))
            except OSError:
                s.close()

        end = time.monotonic() + max(0.0, float(timeout))
        step = max(0.1, float(retry_interval))
        next_send = 0.0
        counter = 0
        while socks:
            now = time.monotonic()
            if now >= next_send:
                pkt = udp_envelope(counter, message(DISCOVERY_REQ))
                for s, targets in sock_targets:
                    for dst in targets:
                        try:
                            s.sendto(pkt, dst)
                        except OSError:
                            pass
                counter += 1
                next_send = now + step
            rem = end - time.monotonic()
            if rem <= 0:
                break
            wait = min(rem, max(0.02, next_send - time.monotonic()), 0.1)
            readable, _, _ = select.select(socks, [], [], wait)
            for s in readable:
                while True:
                    try:
                        d, addr = s.recvfrom(4096)
                    except (BlockingIOError, OSError):
                        break
                    if len(d) < 22 or read_header(d[8:])[2] != DISCOVERY_RES:
                        continue
                    try:
                        el, _ = read_xml(d[22:])
                    except (ET.ParseError, struct.error, NetError):
                        continue
                    info = dict(el.attrib)
                    info.setdefault("Host", addr[0])
                    info.setdefault("Port", str(port))
                    info.setdefault("Via", "udp")
                    key = info.get("UUID") or f"{info['Host']}:{info['Port']}"
                    found.setdefault(key, info)
                    seen_endpoints.add((info["Host"], int(info["Port"])))
    finally:
        for s in socks:
            s.close()

    if tcp_fallback and candidates:
        missing = [(h, p, b) for h, p, b in candidates if (h, p) not in seen_endpoints]
        for h, p in _tcp_probe_candidates(missing, timeout=min(0.45, max(0.15, float(timeout) * 0.25))):
            key = f"{h}:{p}"
            if (h, p) not in seen_endpoints:
                found.setdefault(key, {"Host": h, "Port": str(p), "UUID": "", "Via": "tcp"})
                seen_endpoints.add((h, p))

    return list(found.values())


# ---------------------------------------------------------------- driver

class NetSonar:
    """TCP connection to a sonar (real or emulated). Reader thread + wait by message ID (§4)."""

    def __init__(self, host, port=PORT, timeout=10.0, sync_clock=True):
        if host.count(":") == 1:
            host, p = host.rsplit(":", 1)
            port = int(p)
        self.host, self.port, self.timeout = host, port, timeout
        try:
            self._sock = socket.create_connection((host, port), timeout=min(5.0, float(timeout)))
        except OSError as e:
            raise NetError(f"cannot connect to the sonar at {host}:{port}: {e}") from None
        self._sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        self._sock.settimeout(None)
        self._next_id = 1
        self._lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._waiting = {}                # id → [Event, response]
        self._closed = False
        self._error = None
        self.clock_offset = 0.0           # sonar clock − local clock (s)
        self.heads, self.config = [], None
        self.network = None               # NetworkSettings parsed from <network>, if reported
        self.sonar_type = self.name = self.serial = self.firmware = None
        self.fpga = 0
        self.external_trigger_present = False
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()
        try:
            self._configure(self.request(SETTINGS_REQ, struct.pack(">IB", MASK_ALL, ALL_HEADS)))
            if sync_clock:
                self.sync_clock()
        except Exception:
            self.close()
            raise

    # --- context ---
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()

    def close(self):
        self._closed = True
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self._sock.close()
        with self._lock:
            for target in self._waiting.values():
                target[0].set()
        if threading.current_thread() is not self._reader:
            self._reader.join(2)

    # --- transport ---
    def _recv_into(self, n):
        buf = bytearray(n)
        view = memoryview(buf)
        got = 0
        while got < n:
            k = self._sock.recv_into(view[got:])
            if not k:
                raise NetError("connection closed by the sonar")
            got += k
        return buf

    def _read_loop(self):
        try:
            while not self._closed:
                hdr = self._recv_into(14)
                size, version, kind, ident = read_header(hdr)
                if size < 14 or size > MAX_MESSAGE_SIZE:
                    raise NetError(f"message with size {size}")
                body = self._recv_into(size - 14) if size > 14 else b""
                if version != 1:
                    continue
                with self._lock:
                    target = self._waiting.get(ident) if ident else None
                if target:
                    target[1] = (kind, body)
                    target[0].set()
                elif kind == SETTINGS_UPDATE:           # unsolicited update from the sonar
                    try:
                        self._configure((kind, body), partial=True)
                    except Exception:
                        pass
        except Exception as e:  # noqa: BLE001 — passed on to whoever is waiting
            if not self._closed:
                self._error = e
            with self._lock:
                for target in self._waiting.values():
                    target[0].set()

    def send(self, kind, body=b"", ident=0):
        try:
            with self._send_lock:
                self._sock.sendall(message(kind, body, ident))
        except OSError as e:
            raise NetError(f"send failed: {e}") from None

    def request(self, kind, body=b"", timeout=None):
        """Sends with a new ID and waits for the response with the same ID → (type, body)."""
        with self._lock:
            if self._closed:
                raise NetError("connection closed")
            if self._error is not None:
                raise NetError(f"connection lost: {self._error}")
            ident = self._next_id
            self._next_id = (self._next_id % 0xFFFFFFFF) + 1
            target = self._waiting[ident] = [threading.Event(), None]
        wait_s = self.timeout if timeout is None else timeout
        try:
            self.send(kind, body, ident)
            if not target[0].wait(wait_s):
                raise NetError(f"no response to request {kind:#x} (ID {ident})")
            if target[1] is None:
                raise NetError(f"connection lost: {self._error or 'closed'}")
            return target[1]
        finally:
            with self._lock:
                self._waiting.pop(ident, None)

    # --- configuration ---
    def _configure(self, response, partial=False):
        kind, body = response
        if kind != SETTINGS_UPDATE:
            raise NetError(f"expected SettingsUpdate, got type {kind:#x}")
        sonar, attachments = read_xml(body)
        if sonar.tag != "Sonar":
            raise NetError(f"expected <Sonar>, got <{sonar.tag}>")
        if partial:
            net_cfg = network_from_xml(sonar)
            with self._lock:
                if net_cfg is not None:
                    self.network = net_cfg
                for head in sonar.findall("Head"):
                    i = _i(head, "id")
                    st = head.find("Settings")
                    if st is not None and 0 <= i < len(self.heads):
                        self._apply_settings(self.heads[i], st.attrib)
            return
        self.config = sonar
        self.network = network_from_xml(sonar)
        self.sonar_type = _i(sonar, "Type") if sonar.get("Type") is not None else None
        self.name = sonar.findtext("Name") or ""
        self.serial = sonar.get("SerialNumber")
        self.external_trigger_present = (sonar.get("ExternalTriggerPresent") or "0").strip().lower() in ("1", "true")
        rev = sonar.find("Revision")
        self.firmware = _i(rev, "Firmware") if rev is not None else None
        self.fpga = _i(rev, "FPGA") if rev is not None else 0
        heads = sorted(sonar.findall("Head"), key=lambda h: _i(h, "id"))
        if not heads:
            raise NetError("the sonar reported no heads")
        self.heads = [head_from_xml(h, attachments) for h in heads]

    @staticmethod
    def _apply_settings(cfg, attrs):
        if "WindowStart" in attrs:
            cfg.window_start = float(attrs["WindowStart"])
        if "WindowStop" in attrs:
            cfg.window_stop = float(attrs["WindowStop"])
        if "Gain" in attrs:
            cfg.gain = float(attrs["Gain"])
        if "TVG" in attrs:
            cfg.tvg_slope = float(attrs["TVG"])
        if "SoundSpeed" in attrs:
            cfg.sound_speed = int(float(attrs["SoundSpeed"]))
        if "PingInterval" in attrs:
            cfg.ping_interval = int(float(attrs["PingInterval"]))

    def sync_clock(self):
        """TimeRequest: offset = sonar clock − local midpoint; ping times are corrected by it (§4.4)."""
        t0 = time.time()
        kind, body = self.request(TIME_REQ, struct.pack(">IH", int(t0), int(t0 % 1 * 1000)))
        t1 = time.time()
        if kind != TIME_RES or len(body) < 12:
            raise NetError("invalid TimeResponse")
        s, ms = struct.unpack_from(">IH", body, 6)
        self.clock_offset = (s + ms / 1000.0) - (t0 + t1) / 2
        return self.clock_offset

    def _settings(self, head, **attrs):
        sonar = ET.Element("Sonar")
        h = ET.SubElement(sonar, "Head", id=str(head))
        ET.SubElement(h, "Settings", **{k: f"{v:.6f}" if isinstance(v, float) else str(v)
                                        for k, v in attrs.items()})
        try:
            with self._send_lock:
                self._sock.sendall(xml_message(SETTINGS_UPDATE, sonar))
        except OSError as e:
            raise NetError(f"settings send failed: {e}") from None

    def adjust_range(self, head, start, stop):
        """Settings update with the range: the sonar does not reply (§4.2)."""
        cfg = self.heads[head]
        start = max(cfg.range_min, min(float(start), cfg.range_max))
        stop = max(start, min(float(stop), cfg.range_max))
        self._settings(head, WindowStart=start, WindowStop=stop)
        with self._lock:
            cfg.window_start = start
            cfg.window_stop = stop

    def adjust_gain(self, head, gain):
        self._settings(head, Gain=float(gain))
        self.heads[head].gain = float(gain)

    def adjust_tvg(self, head, tvg):
        self._settings(head, TVG=float(tvg))
        self.heads[head].tvg_slope = float(tvg)

    def adjust_sound_speed(self, head, speed):
        """Sets the sonar's speed of sound in water (m/s) for `head`."""
        c = int(round(float(speed)))
        if not 500 <= c <= 2500:
            raise ValueError(f"sound speed out of range (500..2500 m/s): {speed}")
        self._settings(head, SoundSpeed=c)
        with self._lock:
            self.heads[head].sound_speed = c
        return c

    def adjust_fluid_type(self, head, fluid):
        """Sets sound speed by fluid preset ('saltwater'/0 -> 1540 m/s, 'freshwater'/1 -> 1480 m/s)."""
        key = fluid.strip().lower() if isinstance(fluid, str) else fluid
        if key not in FLUID_SOUND_SPEED:
            raise ValueError(f"unknown fluid type {fluid!r} (use 'saltwater' or 'freshwater')")
        return self.adjust_sound_speed(head, FLUID_SOUND_SPEED[key])

    def adjust_ping_interval(self, head, milliseconds):
        """Sets the ping acquisition interval in ms (0 = free-run / on-demand)."""
        ms = int(round(float(milliseconds)))
        if ms < 0:
            raise ValueError(f"ping interval must be >= 0 ms (got {milliseconds})")
        self._settings(head, PingInterval=ms)
        with self._lock:
            self.heads[head].ping_interval = ms
        return ms

    # --- status & temperature (§3.3) ---
    def status(self):
        """StatusRequest (0x0010) → SonarStatus (internal temperature and hardware trigger state)."""
        kind, body = self.request(STATUS_REQ)
        if kind != STATUS_RES:
            raise NetError(f"expected StatusResponse, got type {kind:#x}")
        el, _ = read_xml(body)
        return status_from_xml(el)

    def temperature(self):
        """Internal sonar temperature in °C, or None if the head has no temperature sensor."""
        return self.status().temperature

    # --- external hardware trigger (0x0020..0x0022) ---
    def _check_trigger(self, force=False):
        if not force and not self.external_trigger_present:
            raise NetError("external hardware trigger is not present on this sonar")

    def enable_external_trigger(self, delay_ms=0, force=False):
        """Enables hardware trigger input (0x0020) with delay clamped to 0..100 ms."""
        self._check_trigger(force)
        delay = max(0, min(int(round(float(delay_ms))), MAX_TRIGGER_DELAY_MS))
        self.send(ENABLE_TRIGGER, struct.pack(">B", delay))
        return delay

    def disable_external_trigger(self, force=False):
        """Disables external hardware trigger (0x0021)."""
        self._check_trigger(force)
        self.send(DISABLE_TRIGGER)

    def enable_external_trigger_output(self, event=TRIGGER_START_TX, force=False):
        """Enables hardware trigger output (0x0022) on start_tx (0), end_tx (1), or end_acq (2)."""
        self._check_trigger(force)
        key = event.strip().lower() if isinstance(event, str) else int(event)
        if key not in TRIGGER_EVENTS:
            raise ValueError(f"unknown trigger output event {event!r} (use start_tx, end_tx, or end_acq)")
        ev = TRIGGER_EVENTS[key]
        self.send(ENABLE_TRIGGER_OUTPUT, struct.pack(">I", ev))
        return ev

    # --- network configuration (§4.5) ---
    def network_settings(self):
        """Requests the sonar's stored <network> configuration (MASK_NETWORK=0x20)."""
        kind, body = self.request(SETTINGS_REQ, struct.pack(">IB", MASK_NETWORK, ALL_HEADS))
        if kind != SETTINGS_UPDATE:
            raise NetError(f"expected SettingsUpdate, got type {kind:#x}")
        sonar, _ = read_xml(body)
        if sonar.tag != "Sonar":
            raise NetError(f"expected <Sonar>, got <{sonar.tag}>")
        ns = network_from_xml(sonar)
        if ns is None:
            raise NetError("the sonar did not report <network> settings")
        with self._lock:
            self.network = ns
        return ns

    def set_network_settings(self, *, ip=None, mask=None, gateway=None, dhcp_client=None,
                             dhcp_server=None, multicast=None, multicast_port=None, verify=True):
        """Updates and commits the sonar's IPv4 settings (takes effect after a >= 10 s power cycle).

        Unspecified fields keep their current values on the sonar. Sends SettingsUpdate (0x0004)
        followed by SettingsCommit (0x0007, mode=0), then reads back via MASK_NETWORK when verify=True.
        """
        cur = self.network or self.network_settings()
        new_dhcp_client = cur.dhcp_client if dhcp_client is None else bool(dhcp_client)
        if dhcp_server is None:
            new_dhcp_server = False if new_dhcp_client else cur.dhcp_server
        else:
            new_dhcp_server = bool(dhcp_server)
        ns = NetworkSettings(
            ip=cur.ip if ip is None else str(ip).strip(),
            mask=cur.mask if mask is None else str(mask).strip(),
            gateway=cur.gateway if gateway is None else str(gateway).strip(),
            dhcp_client=new_dhcp_client,
            dhcp_server=new_dhcp_server,
            multicast=cur.multicast if multicast is None else str(multicast).strip(),
            multicast_port=cur.multicast_port if multicast_port is None else int(multicast_port),
        )
        sonar = network_to_xml(ns)
        try:
            with self._send_lock:
                self._sock.sendall(xml_message(SETTINGS_UPDATE, sonar))
                self._sock.sendall(message(SETTINGS_COMMIT, struct.pack(">II", COMMIT_SAVE, 0)))
        except OSError as e:
            raise NetError(f"network settings commit failed: {e}") from None
        if verify:
            return self.network_settings()
        with self._lock:
            self.network = ns
        return ns

    def revert_factory_settings(self, verify=True):
        """Reverts all user settings on the sonar to factory defaults (IP 192.168.1.45) on next boot."""
        self.send(SETTINGS_COMMIT, struct.pack(">II", COMMIT_FACTORY, 0))
        if verify:
            return self.network_settings()
        return None

    # --- pings ---
    def ping(self, head=0, flags=PING_FLAGS, parameter=0xFFFFFFFF):
        """PingRequest over TCP → Ping (§4.3)."""
        kind, body = self.request(PING_REQ, struct.pack(">III", head, flags, parameter))
        if kind != PING_RES:
            raise NetError(f"expected PingResponse, got type {kind:#x}")
        el, attachments = read_xml(body)
        if el.tag != "Ping":
            raise NetError(f"expected <Ping>, got <{el.tag}>")
        cfg = self.heads[_i(el, "Head", head)]
        if el.get("SoundSpeed") is not None:
            cfg.sound_speed = _i(el, "SoundSpeed")
        return ping_from_xml(el, attachments, cfg, self.clock_offset)

    def pings(self, head=0, n=None):
        """Generator of continuous pings."""
        k = 0
        while n is None or k < n:
            yield self.ping(head)
            k += 1
