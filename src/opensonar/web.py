"""`opensonar web`: a small web page to run the service from a browser (embedded computers, BlueOS).

GET  /                    the page
GET  /register_service    BlueOS sidebar entry
GET  /api/status          service status; POST /api/<command> with a JSON body runs that command
GET  /files               recordings in the data folder; GET /files/<name> downloads one
GET  /stream.mjpg         live MJPEG video of one head (?head=0&fps=10&width=800): browser, VLC, ground station

Only the standard library; the commands go to the service (`opensonar server`) through opensonar.client.
The service has no authentication, so neither has this page: keep it on the vehicle network.
"""
import json
import os
import re
import shutil
import signal
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, unquote

from . import __version__
from .server import _lite
from .client import Client, ServerError

COMMANDS = {"status", "sonar_status", "discover", "connect", "disconnect", "heads", "range", "gain", "tvg",
            "sound_speed", "ping_interval", "trigger", "range_profile", "image", "start", "stop",
            "record", "stop_record", "mark"}
RECORDINGS = (".son", ".aris", ".csv")
SERVICE = {"name": "opensonar", "description": "Imaging sonar acquisition and recording", "icon": "mdi-radar",
           "company": "opensonar", "version": __version__, "webpage": "https://github.com/HenriqueReichow/OpenSonar",
           "api": "", "works_in_relative_paths": True}

PAGE = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>opensonar</title><style>
:root{--bg:#06141c;--panel:#0b2330;--line:#1d4a5c;--text:#d7eef2;--dim:#7fa6b0;--teal:#2ec4b6;--coral:#ff6b5b}
body{margin:0;background:var(--bg);color:var(--text);font:15px system-ui,sans-serif}
main{max-width:720px;margin:auto;padding:16px}h1{font-size:20px;color:var(--teal);letter-spacing:.1em}
section{background:var(--panel);border:1px solid var(--line);border-radius:6px;padding:12px;margin:12px 0}
h2{font-size:12px;letter-spacing:.12em;color:var(--dim);margin:0 0 8px}
input,button{font:inherit;background:#04101a;color:var(--text);border:1px solid var(--line);border-radius:4px;padding:6px 10px}
button{background:linear-gradient(#1d4a5c,#0f3040);cursor:pointer}button.go{border-color:var(--teal)}
button.rec{border-color:var(--coral)}input[type=number]{width:70px}label{margin-right:12px}
pre{white-space:pre-wrap;margin:0;color:var(--dim);font-size:13px}a{color:var(--teal)}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}#err{color:var(--coral)}
</style></head><body><main><h1>OPENSONAR</h1>
<section><h2>SONAR</h2><div class="row"><input id="ip" placeholder="IP, e.g. 192.168.1.45">
<label><input type="checkbox" id="aris"> .aris family</label>
<button class="go" onclick="connect()">Connect</button><button onclick="cmd('disconnect')">Disconnect</button></div></section>
<section><h2>PINGING</h2><div id="heads" class="row"></div><div class="row" style="margin-top:8px">
range (m) <input type="number" id="range" step="0.5"><button onclick="setRange()">Set</button>
<button class="go" onclick="start()">Start</button><button onclick="cmd('stop')">Stop</button></div>
<div class="row" style="margin-top:8px">
sound speed (m/s) <input type="number" id="cspeed" value="1540" min="500" max="2500"><button onclick="setSpeed()">Set</button>
<button onclick="setFluid('saltwater',1540)">Salt</button><button onclick="setFluid('freshwater',1480)">Fresh</button>
interval (ms) <input type="number" id="pint" value="0" min="0" max="10000" step="50"><button onclick="setIntervalMs()">Set</button></div></section>
<section><h2>RECORDING</h2><div class="row"><input id="name" placeholder="file name (default: UTC time)">
<button class="rec" onclick="record()">Record</button><button onclick="cmd('stop_record')">Stop recording</button>
<input id="mark" placeholder="note"><button onclick="cmd('mark',{text:$('mark').value})">Mark</button></div></section>
<section><h2>LIVE</h2><img id="live" alt="no image yet: connect and start" style="max-width:100%;display:block;margin:auto">
<div class="row" style="margin-top:8px">head <input type="number" id="lhead" value="0" min="0"><button onclick="live()">Show</button>
<a href="stream.mjpg" id="vlc">stream link (VLC, ground station)</a></div></section>
<section><h2>STATUS</h2><div id="err"></div><pre id="status"></pre></section>
<section><h2>RECORDINGS</h2><div id="files"></div></section></main><script>
const $=id=>document.getElementById(id);
async function cmd(c,args){const r=await fetch('api/'+c,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(args||{})});
 const j=await r.json();$('err').textContent=j.ok?'':j.error;if(c=='connect'||c=='heads')showHeads(j);refresh();return j}
function showHeads(j){if(!j.heads)return;const box=$('heads');box.replaceChildren();for(const h of j.heads){
 const lbl=document.createElement('label'),cb=document.createElement('input');cb.type='checkbox';cb.value=String(h.index);
 if(h.index==0)cb.checked=true;lbl.append(cb,` ${h.index} ${h.model||''} ${h.center_freq?Math.round(h.center_freq/1000)+' kHz':''}`);box.append(lbl)}}
function heads(){return [...document.querySelectorAll('#heads input:checked')].map(e=>+e.value)}
function connect(){cmd('connect',$('aris').checked?{source:$('ip').value||null,family:'aris'}:{source:$('ip').value||null})}
function start(){cmd('start',{heads:heads().length?heads():[0]})}
function setRange(){for(const h of heads())cmd('range',{head:h,stop:+$('range').value})}
function setSpeed(){for(const h of heads())cmd('sound_speed',{head:h,value:+$('cspeed').value})}
function setFluid(name,v){$('cspeed').value=v;for(const h of heads())cmd('sound_speed',{head:h,value:name})}
function setIntervalMs(){for(const h of heads())cmd('ping_interval',{head:h,value:+$('pint').value})}
function record(){const n=$('name').value||new Date().toISOString().replace(/[-:]/g,'').slice(0,15)+'Z';cmd('record',{path:n})}
async function refresh(){try{const s=await (await fetch('api/status')).json();
 let hwLine='';
 if(s.connected&&s.supports_status){try{const r=await fetch('api/sonar_status',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
  const j=await r.json();if(j.ok&&j.status){const t=j.status.temperature;const tr=j.status.trigger;
   const ts=t==null?'N/A':t.toFixed(1)+' °C';
   const trs=!s.external_trigger_present?'not present':(!tr||!tr.enabled?'off':(tr.direction=='output'?'output ('+(tr.output_event_name||tr.output_event)+')':'input ('+tr.delay_ms+' ms)'));
   hwLine=`\\ntemperature: ${ts}  ·  hw trigger: ${trs}`}}catch(_){}}
 const meta=s.connected?`\\nsound speed: ${s.sound_speed??'-'} m/s  ·  ping interval: ${s.ping_interval??0} ms`+(s.firmware?'  ·  fw '+s.firmware:''):'';
 $('status').textContent=`connected: ${s.connected?(s.model?s.model+' · ':'')+s.source+' (serial '+s.serial+')':'no'}${meta}${hwLine}\\npinging: ${s.running?'heads '+s.heads:'no'}`+
 `\\nrecording: ${s.record?s.record.path+' - '+s.record.pings+' pings, '+(s.record.bytes/1e6).toFixed(1)+' MB, '+s.record.elapsed.toFixed(0)+' s':'no'}`+
 (s.error?'\\nerror: '+s.error:'')+(s.warning?'\\nwarning: '+s.warning:'');
 const f=await (await fetch('files')).json();const box=$('files');box.replaceChildren();
 if(!f.length){box.textContent='none'}else{for(const x of f){const d=document.createElement('div'),a=document.createElement('a');
 a.href='files/'+encodeURIComponent(x.name);a.textContent=x.name;d.append(a,` ${(x.bytes/1e6).toFixed(1)} MB`);box.append(d)}}}
 catch(e){$('status').textContent='no answer: '+e}}
function live(){const u='stream.mjpg?head='+(+$('lhead').value||0);$('live').src=u;$('vlc').href=u}
live();
(async function loop(){await refresh();setTimeout(loop,2000)})();
</script></body></html>"""


MAX_BODY_BYTES = 65536


def _safe_filename(name):
    return re.sub(r"[^A-Za-z0-9._-]", "_", os.path.basename(str(name)))


BACKGROUND = (6, 20, 28)                   # where the fan has no data


def fan_jpeg(img, im, range_stop, mapper, width, quality=75):
    """u16 XY image of a ping → JPEG bytes of the colour-mapped fan, cropped to the ping range."""
    import io
    from PIL import Image
    from .display import crop_fan
    img, _ = crop_fan(img, im, range_stop)
    rgba = mapper.map(img)
    rgb = rgba[..., :3].copy()
    rgb[rgba[..., 3] == 0] = BACKGROUND
    pic = Image.fromarray(rgb)
    if pic.width > width:
        pic = pic.resize((width, max(1, round(pic.height * width / pic.width))), Image.BILINEAR)
    buf = io.BytesIO()
    pic.save(buf, "JPEG", quality=quality)
    return buf.getvalue()


def handler(service, data_dir):
    real_data = os.path.realpath(data_dir)
    cmd_timeouts = {"connect": 25.0, "discover": 15.0, "stop": 20.0, "stop_record": 60.0}

    class Handler(BaseHTTPRequestHandler):
        timeout = 30.0

        def log_message(self, *a):
            pass

        def _send(self, code, body, kind="application/json"):
            body = body if isinstance(body, bytes) else json.dumps(body, default=str).encode()
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _call(self, cmd, args):
            if cmd not in COMMANDS:
                return 404, {"ok": False, "error": f"unknown command {cmd!r}"}
            try:
                with Client(service, timeout=cmd_timeouts.get(cmd, 5.0)) as c:
                    return 200, {"ok": True, **c.call(cmd, **args)}
            except ServerError as e:
                return 200, {"ok": False, "error": str(e)}
            except Exception as e:  # noqa: BLE001 — e.g. zmq.ZMQError
                return 502, {"ok": False, "error": str(e)}

        def _stream(self, query):
            """MJPEG of the newest ping of one head, at most `fps` frames/s. The images are made here from
            the raw pings (the service keeps only acquiring); older pings are skipped, never queued."""
            import time
            from urllib.parse import parse_qs
            from .client import Subscriber
            from .display import ColorMapper, colormap
            from .frame import render
            from .son import config_from_dict
            q = {k: v[0] for k, v in parse_qs(query).items()}
            try:
                head, fps, width = int(q.get("head", 0)), float(q.get("fps", 10)), int(q.get("width", 800))
                with Client(service, timeout=5.0) as c:
                    pub = f"{service.rsplit(':', 1)[0]}:{c.status()['pub_port']}"
            except (ValueError, ServerError) as e:
                return self._send(400 if isinstance(e, ValueError) else 502, {"error": str(e)})
            period, width = 1.0 / min(max(fps, 0.2), 30.0), min(max(width, 64), 4096)
            mapper, config = ColorMapper(colormap("Abyss")), (None, None)
            sub = Subscriber(pub, head=head)
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            try:
                while True:
                    t0 = time.monotonic()
                    m = sub.recv(timeout=5)
                    if m is None:
                        continue
                    while (newer := sub.recv(timeout=0)) is not None:
                        m = newer
                    img, im = m.image, m.meta.get("image")
                    if img is None:
                        cid = m.meta.get("config_id")
                        if config[0] != cid:
                            with Client(service, timeout=5.0) as c:
                                d = c.config(head)[0]
                                if "pulse" not in d:                 # a head of frames: the service draws
                                    c.image(True)
                                    continue
                            config = (cid, config_from_dict(d))
                        img, geo = render(config[1], m.ping, "xy", True, crop=True)
                        im = _lite("xy", geo)
                    jpg = fan_jpeg(img, im, m.ping.range_stop, mapper, width)
                    self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % len(jpg)
                                     + jpg + b"\r\n")
                    self.wfile.flush()
                    time.sleep(max(0.0, period - (time.monotonic() - t0)))
            except (BrokenPipeError, ConnectionResetError, ServerError):
                pass
            finally:
                sub.close()

        def do_GET(self):
            path = unquote(self.path.split("?")[0])
            if path in ("/", "/index.html"):
                self._send(200, PAGE.encode(), "text/html; charset=utf-8")
            elif path == "/stream.mjpg":
                self._stream(self.path.partition("?")[2])
            elif path == "/register_service":
                self._send(200, SERVICE)
            elif path == "/api/status":
                self._send(*self._call("status", {}))
            elif path == "/files":
                items = []
                for n in sorted(os.listdir(data_dir)):
                    if not n.lower().endswith(RECORDINGS):
                        continue
                    full = os.path.join(data_dir, n)
                    try:
                        if os.path.isfile(full):
                            items.append({"name": n, "bytes": os.path.getsize(full)})
                    except OSError:
                        continue
                self._send(200, items)
            elif path.startswith("/files/"):
                name = path[7:]
                if (not name or name in (".", "..") or "/" in name or "\\" in name
                        or any(ord(ch) < 32 for ch in name) or not name.lower().endswith(RECORDINGS)):
                    return self._send(404, {"error": "not found"})
                full = os.path.realpath(os.path.join(data_dir, name))
                try:
                    inside = os.path.commonpath([real_data, full]) == real_data
                except ValueError:
                    inside = False
                if not inside or not os.path.isfile(full):
                    return self._send(404, {"error": "no such file"})
                safe_name = _safe_filename(name)
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(os.path.getsize(full)))
                self.send_header("Content-Disposition",
                                 f"attachment; filename=\"{safe_name}\"; filename*=UTF-8''{quote(name)}")
                self.end_headers()
                try:
                    with open(full, "rb") as f:
                        shutil.copyfileobj(f, self.wfile)
                except (BrokenPipeError, ConnectionResetError):
                    pass
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self):
            path = self.path.split("?")[0]
            if not path.startswith("/api/"):
                return self._send(404, {"error": "not found"})
            origin = self.headers.get("Origin")
            host = self.headers.get("Host")
            if origin and host and origin.split("://", 1)[-1].split("/", 1)[0] != host:
                return self._send(403, {"ok": False, "error": "cross-origin request rejected"})
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return self._send(400, {"ok": False, "error": "invalid Content-Length"})
            if length < 0 or length > MAX_BODY_BYTES:
                return self._send(413, {"ok": False, "error": "body too large"})
            try:
                args = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                return self._send(400, {"ok": False, "error": "body is not JSON"})
            if not isinstance(args, dict):
                return self._send(400, {"ok": False, "error": "body must be a JSON object"})
            if path[5:] == "record":                       # recordings always go into the data folder
                safe = _safe_filename(args.get("path", "")).strip("._") or "recording"
                args["path"] = os.path.join(data_dir, safe)
            self._send(*self._call(path[5:], args))
    return Handler


def run(port=9450, bind="0.0.0.0", service="tcp://127.0.0.1:4545", data_dir=".", out=print):
    data_dir = os.path.abspath(data_dir)
    os.makedirs(data_dir, exist_ok=True)
    httpd = ThreadingHTTPServer((bind, port), handler(service, data_dir))
    out(f"opensonar web: http://{bind}:{httpd.server_port}/ (service {service}, recordings in {data_dir})")
    prev_sigterm = None
    if threading.current_thread() is threading.main_thread():
        prev_sigterm = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=httpd.shutdown, daemon=True).start())
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if prev_sigterm is not None:
            signal.signal(signal.SIGTERM, prev_sigterm)
        httpd.server_close()
