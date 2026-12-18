"""Client of the opensonar service (`opensonar server`): commands (REQ) and pings (SUB). Wire format in docs/SERVER.md.

    from opensonar.client import Client, Subscriber
    c = Client()                                   # tcp://127.0.0.1:4545
    c.connect("192.168.1.45"); c.range(0, 1, 20); c.start([0])
    with Subscriber(head=0) as sub:                # tcp://127.0.0.1:4546
        for msg in sub:
            print(msg.meta["utc"], msg.ping.number, msg.image is not None)
"""
import json
import time
from dataclasses import dataclass

import numpy as np

from .server import PUB_PORT, REP_PORT
from .son import OpenSonarError, Ping


class ServerError(OpenSonarError):
    """The service answered a command with an error."""


class Client:
    def __init__(self, address=f"tcp://127.0.0.1:{REP_PORT}", timeout=20.0, context=None):
        import zmq
        self.zmq, self.address, self.timeout = zmq, address, timeout
        self.ctx = context or zmq.Context.instance()
        self._open()

    def _open(self):
        self.sock = self.ctx.socket(self.zmq.REQ)
        self.sock.setsockopt(self.zmq.LINGER, 0)
        self.sock.connect(self.address)

    def call(self, cmd, **args):
        """Sends one command and returns the reply (dict). Raises ServerError if the service reports an error."""
        try:
            self.sock.send(json.dumps({"cmd": cmd, **args}).encode())
            if not self.sock.poll(max(0, int(self.timeout * 1000))):
                self.sock.close(0)                 # a REQ socket without a reply cannot be reused
                self._open()
                raise ServerError(f"no reply from {self.address} in {self.timeout:g} s")
            reply = json.loads(self.sock.recv())
        except ServerError:
            raise
        except BaseException:
            self.sock.close(0)                     # recover from EFSM on KeyboardInterrupt / ZMQError
            self._open()
            raise
        if not reply.pop("ok", False):
            raise ServerError(reply.get("error", "unknown error"))
        return reply

    # one method per command
    def discover(self, timeout=2.5, probe=True, hints=None, tcp_fallback=True):
        args = {"timeout": timeout, "probe": probe, "tcp_fallback": tcp_fallback}
        if hints:
            args["hints"] = list(hints)
        return self.call("discover", **args)["sonars"]

    def connect(self, source=None, **options):
        return self.call("connect", source=source, **options)

    def disconnect(self):
        return self.call("disconnect")

    def heads(self):
        return self.call("heads")

    def sonar_network(self):
        return self.call("sonar_network")["network"]

    def set_sonar_network(self, **kwargs):
        return self.call("set_sonar_network", **kwargs)

    def revert_factory(self):
        return self.call("revert_factory")

    def range(self, head, start, stop):
        return self.call("range", head=head, start=start, stop=stop)

    def gain(self, head, value):
        return self.call("gain", head=head, value=value)

    def tvg(self, head, value):
        return self.call("tvg", head=head, value=value)

    def sound_speed(self, head, value):
        return self.call("sound_speed", head=head, value=value)

    def ping_interval(self, head, value):
        return self.call("ping_interval", head=head, value=value)

    def sonar_status(self):
        return self.call("sonar_status")["status"]

    def trigger(self, mode="disable", delay_ms=0, event="start_tx", force=False):
        return self.call("trigger", mode=mode, delay_ms=delay_ms, event=event, force=force)

    def range_profile(self, head=0, threshold=1000, start_range=0.0, mode="max"):
        return self.call("range_profile", head=head, threshold=threshold, start_range=start_range, mode=mode)["profile"]

    def start(self, heads=(0,), image=False, smooth=True, speed=None):
        """image: False, True (= XY) or a list of "xy"/"rtheta"."""
        heads = [heads] if isinstance(heads, int) else list(heads)
        return self.call("start", heads=heads, image=image, smooth=smooth, speed=speed)

    def image(self, enabled=True, smooth=True, kinds=None, **opts):
        return self.call("image", enabled=enabled, smooth=smooth, kinds=kinds, **opts)

    def config(self, head=None):
        return self.call("config", head=head)["heads"]

    def stop(self):
        return self.call("stop")

    def record(self, path, formats=("son",)):
        formats = [formats] if isinstance(formats, str) else list(formats)
        return self.call("record", path=str(path), formats=formats)

    def stop_record(self):
        return self.call("stop_record")

    def seek(self, index):
        return self.call("seek", index=int(index))

    def step(self, delta=1, image=None, smooth=None):
        return self.call("step", delta=int(delta), image=image, smooth=smooth)

    def mark(self, text=""):
        return self.call("mark", text=str(text))

    def status(self):
        return self.call("status")

    def quit(self):
        return self.call("quit")

    def close(self):
        self.sock.close(0)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


@dataclass
class PingMessage:
    topic: str
    meta: dict             # metadata JSON (docs/SERVER.md §3)
    ping: Ping             # the same object the SDK uses (signals as np.uint16)
    image: object = None   # XY image (np.uint16, rows × cols) or None
    images: dict = None    # kind ("xy", "rtheta") → (np.uint16 image, its metadata)


def decode(parts):
    """Multipart ping message → PingMessage."""
    if len(parts) < 2:
        raise ServerError(f"ping message with only {len(parts)} part(s)")
    try:
        meta = json.loads(bytes(parts[1]))
    except (ValueError, TypeError) as e:
        raise ServerError(f"invalid ping metadata: {e}") from None
    dtype = meta.get("dtype", "<u2")
    arrays = [np.frombuffer(p, dtype).astype(np.uint16, copy=False) for p in parts[2:]]
    n_i, n_q = len(meta["signals"]), len(meta["signals_q"])
    described = meta.get("images")
    if described is None:                                   # older services: at most the XY image
        described = [meta["image"]] if meta.get("image") else []
    need = n_i + n_q + len(described)
    if len(arrays) < need:
        raise ServerError(f"ping message with {len(arrays)} data part(s), expected {need}")
    ping = Ping(meta["number"], meta["timestamp"], meta["tz_offset"], meta["range_start"], meta["range_stop"],
                arrays[:n_i], arrays[n_i:n_i + n_q])
    images = {}
    for k, im in enumerate(described):
        try:
            images[im["kind"]] = (arrays[n_i + n_q + k].reshape(im["rows"], im["cols"]), im)
        except (KeyError, ValueError) as e:
            raise ServerError(f"invalid image part {k}: {e}") from None
    image = images["xy"][0] if "xy" in images else None
    return PingMessage(bytes(parts[0]).decode(), meta, ping, image, images)


class Subscriber:
    """Receives the pings of the service. serial/head select the topic (None = all)."""

    def __init__(self, address=f"tcp://127.0.0.1:{PUB_PORT}", serial=None, head=None, context=None, hwm=16):
        import zmq
        self.zmq = zmq
        self.ctx = context or zmq.Context.instance()
        self.sock = self.ctx.socket(zmq.SUB)
        self.sock.setsockopt(zmq.LINGER, 0)
        self.sock.setsockopt(zmq.RCVHWM, int(hwm))
        if serial is None:
            prefix = "ping/"
        elif head is None:
            prefix = f"ping/{serial}/"
        else:
            prefix = f"ping/{serial}/{head}"
        self.sock.setsockopt(zmq.SUBSCRIBE, prefix.encode())
        self._head = None if head is None else str(head)      # the topic prefix cannot tell 1 from 10
        self.sock.connect(address)

    def recv_raw(self, timeout=None):
        """Next raw multipart ping frame matching head filter, or None after `timeout` seconds."""
        deadline = None if timeout is None else time.monotonic() + max(0.0, float(timeout))
        while True:
            if deadline is not None:
                rem = max(0, int((deadline - time.monotonic()) * 1000))
                if not self.sock.poll(rem):
                    return None
            parts = self.sock.recv_multipart(copy=False)
            if self._head is None or bytes(parts[0]).decode().rsplit("/", 1)[-1] == self._head:
                return parts

    def recv(self, timeout=None):
        """Next ping (PingMessage), or None after `timeout` seconds."""
        parts = self.recv_raw(timeout=timeout)
        return None if parts is None else decode(parts)

    def __iter__(self):
        while True:
            yield self.recv()

    def close(self):
        self.sock.close(0)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


class EventSubscriber:
    """Receives the event marks of the service (topic `event/<serial>`): dicts with utc, timestamp, text…"""

    def __init__(self, address=f"tcp://127.0.0.1:{PUB_PORT}", serial=None, context=None, hwm=64):
        import zmq
        self.ctx = context or zmq.Context.instance()
        self.sock = self.ctx.socket(zmq.SUB)
        self.sock.setsockopt(zmq.LINGER, 0)
        self.sock.setsockopt(zmq.RCVHWM, int(hwm))
        self._serial = None if serial is None else str(serial)
        self.sock.setsockopt(zmq.SUBSCRIBE, ("event/" if serial is None else f"event/{serial}").encode())
        self.sock.connect(address)

    def recv(self, timeout=None):
        deadline = None if timeout is None else time.monotonic() + max(0.0, float(timeout))
        while True:
            if deadline is not None:
                rem = max(0, int((deadline - time.monotonic()) * 1000))
                if not self.sock.poll(rem):
                    return None
            parts = self.sock.recv_multipart()
            if len(parts) < 2:
                continue
            if self._serial is None or parts[0].decode() == f"event/{self._serial}":
                return json.loads(parts[1])

    def close(self):
        self.sock.close(0)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()
