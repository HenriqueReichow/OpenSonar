"""Command line.

opensonar export FILE.son|.aris|.ddf|.oculus|.glf DIR/ [--format png|tiff|npz] [--type xy|rtheta] [--ping N]
opensonar live IP|FILE.son [--head N] [--range [START] STOP] [--gain G] [--tvg T] [--npz DIR] [--record FILE.son] [--pings N]
opensonar record IP|FILE OUT [--head N ...] [--range [START] STOP] [--split MIN] [--duration S] [--pings N]
opensonar discover
opensonar ip IP[:PORT] [--set NEW_IP] [--mask MASK] [--gateway GW] [--dhcp] [--dhcp-server on|off] [--factory-reset]
opensonar server | gui [--host IP] | web | ctl ...   (docs/SERVER.md, docs/EMBEDDED.md)
"""
import argparse
import json
import os
import sys
import time

from .son import SonError, OpenSonarError


def _save(img, geo, kind, fmt, path, ping):
    from .media import save_image
    save_image(img, geo, kind, fmt, path, ping)


def export(path, out_dir, fmt="png", kind="xy", pings=None, out=print, head=0, progress=None):
    """Exports pings of a recording (.son or .aris) as 16-bit PNG/TIFF, NPY or NPZ (one file per ping), or one MP4 video.
    progress(done, total) → False cancels."""
    if fmt == "mp4":
        from .media import export as media_export
        done = media_export(path, out_dir, ["mp4"], kind, pings, head, progress=progress)
        out(f"{done} ping(s) in a video in {out_dir}")
        return done
    from .sdk import open as open_sonar
    with open_sonar(path) as sonar:
        h = sonar.head(head)
        os.makedirs(out_dir, exist_ok=True)
        base = os.path.splitext(os.path.basename(path))[0]
        ext = {"png": "png", "tiff": "tif", "npz": "npz", "npy": "npy"}[fmt]
        n = h.n_pings
        indices = list(range(n) if pings is None else pings)
        suffix = f"_h{head}" if head else ""
        done = 0
        for i in indices:
            if not 0 <= i < n:
                raise SonError(f"ping {i} out of range 0..{n - 1}")
            ping = h.ping(i)
            img, geo = h.image(ping, kind)
            target = os.path.join(out_dir, f"{base}{suffix}_{kind}_{i:05d}.{ext}")
            _save(img, geo, kind, fmt, target, ping)
            done += 1
            if progress is not None and progress(done, len(indices)) is False:
                break
        out(f"{done} {kind} image(s) in {out_dir}")
        return done


def _banner(s, out):
    if s.live:
        out(f"connected: {s.model or 'sonar'} type {s.sonar_type} serial {s.serial} firmware {s.firmware} "
            f"(sonar clock {s.clock_offset:+.3f} s)")
    else:
        out(f"file: {s.model} serial {s.serial}")
    for h in s.heads:
        out(f"  {h!r}")


def live(source, head=0, range_=None, gain=None, tvg=None, npz=None, n_pings=None, window=True,
         record=None, out=print, sound_speed=None, ping_interval=None):
    """Opens the source (sonar on the network or .son), applies the settings and shows/records the XY fan.

    With a window: acquisition, recording and NPZ in a separate process (opensonar.process); the window
    always draws the latest ping. Without a window: everything in this process, ping by ping.
    record: .son (rev 14) with every ping received; npz: one .npz per ping received.
    """
    if window:
        from .process import RemoteSonar
        from .viewer import Viewer
        s = RemoteSonar(source, head, range_, gain, tvg, record, npz)
        try:
            _banner(s, out)
            v = Viewer(s, head, png_dir=npz or ".")
            out("window: space pause · ↑/↓ range · c colours · l log/linear · g grid · s PNG · q quit")
            v.run(n_pings)
        except KeyboardInterrupt:
            out("interrupted")
        finally:
            s.close()
        n = s._stream.received
        if record:
            out(f"{n} ping(s) recorded in {record}")
        return n

    from .sdk import open as open_sonar
    from .writer import raw_writer
    with open_sonar(source) as s:
        _banner(s, out)
        h = s.head(head)
        if range_:
            start, stop = (h.limits[0], range_[0]) if len(range_) == 1 else range_
            h.adjust_range(start, stop)
            out(f"requested range: {max(start, h.limits[0]):.2f}–{min(stop, h.limits[1]):.2f} m")
        if gain is not None:
            h.adjust_gain(gain)
        if tvg is not None:
            h.adjust_tvg(tvg)
        if sound_speed is not None:
            h.adjust_sound_speed(sound_speed)
        if ping_interval is not None:
            h.adjust_ping_interval(ping_interval)
        if npz:
            os.makedirs(npz, exist_ok=True)
        writer, rec_path = raw_writer(record, s) if record else (None, None)
        t0, k = time.monotonic(), 0
        try:
            for p in h.pings(n=n_pings):
                if writer:
                    writer.add(p, head)
                if npz:
                    img, geo = h.image(p, "xy", crop=True)
                    _save(img, geo, "xy", "npz", os.path.join(npz, f"ping_{k:05d}.npz"), p)
                k += 1
                dt = max(time.monotonic() - t0, 1e-6)
                out(f"ping {p.number}: {p.range_start:.2f}–{p.range_stop:.2f} m, "
                    f"{p.signals[0].size if p.signals else p.n_samples} samples, "
                    f"{k / dt:.1f} pings/s")
        except KeyboardInterrupt:
            out("interrupted")
        finally:
            if writer:
                writer.close()
                out(f"{k} ping(s) recorded in {rec_path}")
    return k


def record(source, out_base, heads=(0,), range_=None, gain=None, tvg=None, split=None, duration=None,
            n_pings=None, aris=False, system_type=None, out=print, sound_speed=None, ping_interval=None,
           oculus=False):
    """Headless recording: connects, pings `heads` in turn and writes every ping to `out_base`.son (or .aris),
    starting a new numbered file every `split` minutes. Stops on Ctrl+C, SIGTERM, `duration` s or `n_pings`.
    Returns the list of files written."""
    import signal
    import threading
    from .sdk import NoPing, open as open_sonar
    from .writer import raw_writer

    if split is not None and split <= 0:
        raise ValueError("--split must be > 0")
    prev_sigterm = None
    if threading.current_thread() is threading.main_thread():
        prev_sigterm = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt))
    if os.path.isdir(out_base) or out_base.endswith(os.sep):               # a folder: name by the UTC start time
        out_base = os.path.join(out_base, time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()))
    base = os.path.splitext(out_base)[0] if os.path.splitext(out_base)[1].lower() in (".son", ".aris", ".oculus") \
        else out_base
    if os.path.dirname(base):
        os.makedirs(os.path.dirname(base), exist_ok=True)
    options = {"system_type": system_type} if system_type is not None else {}
    if aris:
        s = open_sonar(source, family="aris", **options)
    else:
        s = open_sonar(source, family="oculus") if oculus else open_sonar(source)
    files, writer, k = [], None, 0
    try:
        _banner(s, out)
        for i in heads:
            h = s.head(i)
            if range_:
                start, stop_ = (h.limits[0], range_[0]) if len(range_) == 1 else range_
                h.adjust_range(start, stop_)
            if gain is not None:
                h.adjust_gain(gain)
            if tvg is not None:
                h.adjust_tvg(tvg)
            if sound_speed is not None:
                h.adjust_sound_speed(sound_speed)
            if ping_interval is not None:
                h.adjust_ping_interval(ping_interval)
        streaming = hasattr(s, "link_status")
        if streaming:
            s.drop_queued()
        t0 = opened = time.monotonic()
        last_report = t0
        while (n_pings is None or k < n_pings) and (duration is None or time.monotonic() - t0 < duration):
            if writer is None or (split and time.monotonic() - opened >= split * 60):
                if writer is not None:
                    writer.close()
                    out(f"closed {files[-1]}")
                writer, path = raw_writer(f"{base}_{len(files):03d}" if split else base, s)
                files.append(path)
                opened = time.monotonic()
                out(f"recording to {path}")
            for i in heads:
                if (n_pings is not None and k >= n_pings) or (duration is not None and time.monotonic() - t0 >= duration):
                    break
                h = s.head(i)
                if h.n_pings is not None and h._next >= h.n_pings:
                    n_pings = k                                 # end of the file
                    break
                try:
                    p = h.ping(timeout=0.5) if streaming else h.ping()
                except NoPing:
                    continue
                writer.add(p, i)
                k += 1
            now = time.monotonic()
            if now - last_report >= 5:
                last_report = now
                out(f"{k} ping(s), {k / max(last_report - t0, 1e-6):.1f} pings/s")
    except KeyboardInterrupt:
        out("stopped")
    finally:
        if prev_sigterm is not None:
            signal.signal(signal.SIGTERM, prev_sigterm)
        try:
            if writer is not None:
                writer.close()
        finally:
            s.close()
        out(f"{k} ping(s) recorded in {len(files)} file(s)")
    return files


CTL_USAGE = """commands:
  status | sonar_status | sonar_network | heads | discover [TIMEOUT] | connect [IP|FILE.son] | disconnect
  range HEAD [START] STOP | gain HEAD G | tvg HEAD T
  sound_speed HEAD MPS|saltwater|freshwater | ping_interval HEAD MS
  frequency HEAD low|high | ping_rate HEAD lowest|low|normal|high|highest|standby   (.oculus)
  trigger disable | trigger input [DELAY_MS] | trigger output [start_tx|end_tx|end_acq]
  range_profile [HEAD] [THRESHOLD] [START_RANGE] [max|first]
  start [HEAD ...] [image] | stop | record FILE.son | stop_record | mark [TEXT ...]
  seek PING | step [DELTA] (files) | quit"""


def sonar_ip(source, *, ip=None, mask=None, gateway=None, dhcp=False, dhcp_server=None,
             multicast=None, factory_reset=False, out=print):
    """Reads or updates a P900/M900 sonar's stored IPv4 configuration (takes effect after >= 10 s power cycle)."""
    from .net import NetSonar
    if factory_reset and any(v is not None for v in (ip, mask, gateway, dhcp_server, multicast)) or (factory_reset and dhcp):
        raise ValueError("--factory-reset cannot be combined with other IP options")
    if dhcp and ip is not None:
        raise ValueError("--dhcp cannot be combined with --set")
    with NetSonar(source, sync_clock=False) as s:
        if factory_reset:
            ns = s.revert_factory_settings()
            out("reverted to factory defaults (192.168.1.45)")
            if ns is not None:
                out(f"  ip={ns.ip} mask={ns.mask} gateway={ns.gateway!r} "
                    f"dhcp_client={ns.dhcp_client} dhcp_server={ns.dhcp_server}")
            out("power-cycle the sonar (leave power off for >= 10 s) to apply")
            return ns
        changing = dhcp or any(v is not None for v in (ip, mask, gateway, dhcp_server, multicast))
        if not changing:
            ns = s.network_settings()
            mode = "DHCP client" if ns.dhcp_client else "static"
            out(f"{s.name or 'sonar'} (serial {s.serial}) network: {mode}")
            out(f"  ip={ns.ip}  mask={ns.mask}  gateway={ns.gateway or '-'}")
            out(f"  dhcp_server={'on' if ns.dhcp_server else 'off'}"
                + (f"  multicast={ns.multicast}" if ns.multicast else ""))
            return ns
        ns = s.set_network_settings(
            ip=ip, mask=mask, gateway=gateway,
            dhcp_client=True if dhcp else (False if ip is not None else None),
            dhcp_server=dhcp_server, multicast=multicast,
        )
        mode = "DHCP client" if ns.dhcp_client else "static"
        out(f"saved to sonar ({mode}): ip={ns.ip}  mask={ns.mask}  gateway={ns.gateway or '-'}  "
            f"dhcp_server={'on' if ns.dhcp_server else 'off'}")
        out("power-cycle the sonar (leave power off for >= 10 s) to apply")
        return ns


def _is_local_addr(address):
    return any(h in address for h in ("127.0.0.1", "localhost", "[::1]"))


def ctl(address, words, out=print):
    """`opensonar ctl`: one command to the service; prints the JSON reply."""
    from .client import Client
    if not words:
        raise ValueError("no command\n" + CTL_USAGE)
    cmd, a = words[0], words[1:]
    if cmd == "start":
        num = [float(x) for x in a if x != "image"]
    elif cmd in ("range", "gain", "tvg"):
        num = [float(x) for x in a]
    else:
        num = []
    local = _is_local_addr(address)
    if cmd == "range" and len(num) in (2, 3):
        args = {"head": int(num[0]), "start": num[1] if len(num) == 3 else None, "stop": num[-1]}
    elif cmd in ("gain", "tvg") and len(num) == 2:
        args = {"head": int(num[0]), "value": num[1]}
    elif cmd == "sound_speed" and len(a) == 2:
        val = a[1]
        args = {"head": int(a[0]), "value": float(val) if val.replace(".", "", 1).isdigit() else val}
    elif cmd == "ping_interval" and len(a) == 2:
        args = {"head": int(a[0]), "value": int(a[1])}
    elif cmd in ("frequency", "ping_rate") and len(a) == 2:
        args = {"head": int(a[0]), "value": a[1]}
    elif cmd == "trigger" and 1 <= len(a) <= 2:
        mode = a[0].lower()
        if mode in ("disable", "off", "none") and len(a) == 1:
            args = {"mode": "disable"}
        elif mode == "input":
            args = {"mode": "input", "delay_ms": int(a[1]) if len(a) == 2 else 0}
        elif mode == "output":
            args = {"mode": "output", "event": a[1] if len(a) == 2 else "start_tx"}
        else:
            raise ValueError(f"bad trigger command: {' '.join(words)}\n" + CTL_USAGE)
    elif cmd == "range_profile" and len(a) <= 4:
        args = {}
        if len(a) >= 1:
            args["head"] = int(a[0])
        if len(a) >= 2:
            args["threshold"] = int(a[1])
        if len(a) >= 3:
            args["start_range"] = float(a[2])
        if len(a) >= 4:
            args["mode"] = a[3]
    elif cmd == "start":
        args = {"heads": [int(x) for x in num] or [0], "image": "image" in a}
    elif cmd == "record" and len(a) == 1:
        args = {"path": os.path.abspath(a[0]) if local else a[0]}
    elif cmd == "connect" and len(a) <= 1:
        args = {"source": (a[0] if not a or not local or not os.path.exists(a[0]) else os.path.abspath(a[0])) if a else None}
    elif cmd == "discover" and len(a) <= 1:
        args = {"timeout": float(a[0])} if a else {}
    elif cmd == "mark":
        args = {"text": " ".join(a)}
    elif cmd == "seek" and len(a) == 1:
        args = {"index": int(a[0])}
    elif cmd == "step" and len(a) <= 1:
        args = {"delta": int(a[0]) if a else 1}
    elif cmd in ("status", "sonar_status", "sonar_network", "heads", "disconnect", "stop", "stop_record", "quit") and not a:
        args = {}
    else:
        raise ValueError(f"bad command: {' '.join(words)}\n" + CTL_USAGE)
    with Client(address) as c:
        reply = c.call(cmd, **args)
    out(json.dumps(reply, indent=2, default=str))
    return reply


def main(argv=None):
    ap = argparse.ArgumentParser(prog="opensonar", description="Open software for imaging sonars: reads .son, .aris, .ddf, .oculus and .glf "
                                 "recordings; drives P900/M900, .aris and .oculus sonars live.")
    sub = ap.add_subparsers(dest="command", required=True)
    ex = sub.add_parser("export", help="export images from a .son, .aris, .ddf, .oculus or .glf file")
    ex.add_argument("file", help=".son, .aris, .ddf, .oculus or .glf file")
    ex.add_argument("out_dir", help="output directory")
    ex.add_argument("--format", choices=("png", "tiff", "npy", "npz", "mp4"), action="append",
                    help="png/tiff: lossless 16 bit; npy: uint16 array; npz: uint16 array + metadata; "
                         "mp4: colour video (Abyss, auto intensity); repeatable (default: png)")
    ex.add_argument("--type", choices=("xy", "rtheta"), default="xy", help="Cartesian fan or R-Theta (default: xy)")
    ex.add_argument("--ping", type=int, action="append",
                    help="ping index (0 = first); can be repeated; default: all")
    lv = sub.add_parser("live", help="live XY fan through the native driver, or playback of a .son")
    lv.add_argument("source", help="sonar IP (or ip:port), or a .son file")
    lv.add_argument("--head", type=int, default=0, help="head (default: 0)")
    lv.add_argument("--range", type=float, nargs="+", metavar="M",
                    help="stop range, or start and stop, in metres")
    lv.add_argument("--gain", type=float, help="gain")
    lv.add_argument("--tvg", type=float, help="TVG")
    lv.add_argument("--sound-speed", type=float, help="sound speed in water (m/s)")
    lv.add_argument("--ping-interval", type=int, help="ping interval in ms (0 = free-run)")
    lv.add_argument("--npz", metavar="DIR", help="write one .npz per ping (XY image + metadata)")
    lv.add_argument("--record", metavar="FILE.son", help="record every ping in a .son (rev 14)")
    lv.add_argument("--pings", type=int, help="stop after N pings (default: until closed/Ctrl+C)")
    lv.add_argument("--no-window", action="store_true", help="no window (terminal/NPZ only)")
    rc = sub.add_parser("record", help="record without a window or service (embedded use)")
    rc.add_argument("source", help="sonar IP (or ip:port), or a recording to copy")
    rc.add_argument("out", help="output file name (.son, .aris or .oculus is added), or a folder to name the file by the UTC start time")
    rc.add_argument("--head", type=int, action="append", help="head to ping (repeatable; default: 0)")
    rc.add_argument("--range", type=float, nargs="+", metavar="M", help="stop range, or start and stop, in metres")
    rc.add_argument("--gain", type=float, help="gain")
    rc.add_argument("--tvg", type=float, help="TVG")
    rc.add_argument("--sound-speed", type=float, help="sound speed in water (m/s)")
    rc.add_argument("--ping-interval", type=int, help="ping interval in ms (0 = free-run)")
    rc.add_argument("--split", type=float, metavar="MIN", help="start a new numbered file every MIN minutes")
    rc.add_argument("--duration", type=float, metavar="S", help="stop after S seconds")
    rc.add_argument("--pings", type=int, help="stop after N pings")
    rc.add_argument("--aris", action="store_true", help="the sonar is of the .aris family")
    rc.add_argument("--system-type", type=int, help=".aris family: system type, when no beacon is heard")
    rc.add_argument("--oculus", action="store_true", help="the sonar is of the .oculus family (records .oculus)")
    ds = sub.add_parser("discover", help="look for sonars on the network (multicast, broadcast, ARP OUI, TCP fallback)")
    ds.add_argument("--timeout", type=float, default=2.5, help="seconds to wait (default: 2.5)")
    ds.add_argument("--hint", action="append", metavar="IP", help="extra sonar IP (or ip:port) to probe directly")
    ds.add_argument("--no-tcp-fallback", action="store_true", help="skip TCP port-1149 fallback probing")
    ip_cmd = sub.add_parser("ip", help="read or change a P900/M900 sonar's IPv4 settings (applies after power cycle)")
    ip_cmd.add_argument("source", help="current sonar IP (or ip:port)")
    ip_cmd.add_argument("--set", dest="new_ip", metavar="IP", help="new static IPv4 address (e.g. 192.168.2.45)")
    ip_cmd.add_argument("--mask", metavar="MASK", help="IPv4 subnet mask (default: keep current, e.g. 255.255.255.0)")
    ip_cmd.add_argument("--gateway", metavar="GW", help="IPv4 gateway (use '' to clear)")
    ip_cmd.add_argument("--dhcp", action="store_true", help="switch sonar to DHCP client mode")
    ip_cmd.add_argument("--dhcp-server", choices=("on", "off"),
                        help="enable/disable the sonar's built-in DHCP server (use 'off' on shared ROV/BlueOS networks)")
    ip_cmd.add_argument("--multicast", metavar="IP", help="IPv4 multicast address (use '' to clear)")
    ip_cmd.add_argument("--factory-reset", action="store_true",
                        help="revert all sonar user settings to factory defaults (192.168.1.45)")
    sv = sub.add_parser("server", help="service: owns the sonar, records, publishes pings over ZeroMQ (docs/SERVER.md)")
    sv.add_argument("source", nargs="?", help="connect right away to this IP (ip:port) or .son; default: wait for `connect`")
    sv.add_argument("--bind", default="127.0.0.1", help="interface to listen on (default: 127.0.0.1; 0.0.0.0 = all)")
    sv.add_argument("--rep-port", type=int, default=4545, help="command port (default: 4545)")
    sv.add_argument("--pub-port", type=int, default=4546, help="ping port (default: 4546)")
    sv.add_argument("--head", type=int, action="append", help="head to ping with SOURCE (repeatable; default: 0)")
    sv.add_argument("--image", action="store_true", help="also publish the XY image (u16) of every ping")
    sv.add_argument("--record", metavar="FILE.son", help="record every ping from the start (with SOURCE)")
    gu = sub.add_parser("gui", help="graphical interface (starts the service by itself if needed)")
    gu.add_argument("--host", help="use the service of another machine (started there with --bind 0.0.0.0)")
    gu.add_argument("--server-images", action="store_true",
                    help="with --host: the other machine makes the images (default: it only forwards the raw "
                         "pings and this computer makes them)")
    sub.add_parser("network", help="activate the opensonar-net network profile (192.168.1.10/24 + 169.254.10.10/16 on the wired card)")
    wb = sub.add_parser("web", help="web page to run the service from a browser (embedded computers, BlueOS)")
    wb.add_argument("--port", type=int, default=9450, help="HTTP port (default: 9450)")
    wb.add_argument("--bind", default="0.0.0.0", help="interface to listen on (default: all)")
    wb.add_argument("--service", default="tcp://127.0.0.1:4545", help="service command address")
    wb.add_argument("--data", default=".", help="folder for the recordings (default: current folder)")
    ct = sub.add_parser("ctl", help="send one command to the service", epilog=CTL_USAGE,
                        formatter_class=argparse.RawDescriptionHelpFormatter)
    ct.add_argument("--address", default="tcp://127.0.0.1:4545", help="service command address")
    ct.add_argument("words", nargs=argparse.REMAINDER, help="command and arguments")
    args = ap.parse_args(argv)
    try:
        if args.command == "network":
            from . import netsetup
            try:
                print(netsetup.setup())
            except netsetup.NetSetupError as e:
                print(f"error: {e}", file=sys.stderr)
                return 1
            return 0
        if args.command == "gui":
            from .gui import main as gui_main
            return gui_main(host=args.host, server_images=args.server_images)
        if args.command == "server":
            from .server import run
            run(args.source, args.bind, args.rep_port, args.pub_port, args.head, args.image, args.record)
        elif args.command == "web":
            from .web import run as web_run
            web_run(args.port, args.bind, args.service, args.data)
        elif args.command == "ctl":
            ctl(args.address, args.words)
        elif args.command == "export":
            for fmt in dict.fromkeys(args.format or ["png"]):
                export(args.file, args.out_dir, fmt, args.type, args.ping)
        elif args.command == "record":
            if args.range and len(args.range) > 2:
                ap.error("--range takes 1 or 2 values")
            record(args.source, args.out, args.head or [0], args.range, args.gain, args.tvg, args.split,
                   args.duration, args.pings, args.aris, args.system_type,
                   sound_speed=args.sound_speed, ping_interval=args.ping_interval, oculus=args.oculus)
        elif args.command == "ip":
            ds_val = None if args.dhcp_server is None else (args.dhcp_server == "on")
            sonar_ip(args.source, ip=args.new_ip, mask=args.mask, gateway=args.gateway,
                     dhcp=args.dhcp, dhcp_server=ds_val, multicast=args.multicast,
                     factory_reset=args.factory_reset)
        elif args.command == "discover":
            from .net import discover
            found = discover(args.timeout, hints=args.hint or (), tcp_fallback=not args.no_tcp_fallback)
            for a in found:
                via = f"  [{a['Via']}]" if a.get("Via") else ""
                print(f"{a.get('Host')}:{a.get('Port')}  UUID={a.get('UUID', '')}  "
                      f"multicast={a.get('MulticastIP', '')}:{a.get('MulticastPort', '')}{via}")
            if not found:
                print("no sonar answered")
                return 1
        else:
            if args.range and len(args.range) > 2:
                ap.error("--range takes 1 or 2 values")
            live(args.source, args.head, args.range, args.gain, args.tvg, args.npz, args.pings,
                 not args.no_window, args.record,
                 sound_speed=args.sound_speed, ping_interval=args.ping_interval)
    except KeyboardInterrupt:
        return 130
    except (OpenSonarError, OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except Exception as e:  # noqa: BLE001 — e.g. zmq.ZMQError does not inherit OSError
        if type(e).__module__.startswith("zmq"):
            print(f"error: {e}", file=sys.stderr)
            return 1
        raise
    return 0


if __name__ == "__main__":
    sys.exit(main())
