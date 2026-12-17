# Embedded use (Raspberry Pi, small computers, BlueOS)

The core of opensonar (driver, recording, service, command line) needs only NumPy, Pillow and pyzmq:
no Qt, no graphical interface. It runs on ARM (`aarch64`, `armv7`) as well as on x86. The graphical
interface stays on the topside computer and can use the service running on the vehicle.

## Install without the graphical interface

The `.deb` and the AppImage are x86_64 only. On a Raspberry Pi (Raspberry Pi OS 64-bit or Ubuntu arm64)
or any Linux computer without a screen:

```sh
sudo apt install python3-venv git
git clone https://github.com/HenriqueReichow/OpenSonar && cd OpenSonar
sudo sh packaging/install-embedded.sh
```

This creates `/opt/opensonar` (about 120 MB), links `opensonar` into `/usr/local/bin` and installs two
systemd units, both off: `opensonar-server` and `opensonar-record`. In your own Python environment:
`pip install "opensonar[server]"` from the repository.

## Record from boot

`opensonar record` connects, pings the chosen heads in turn and writes every ping, without a window
or the service:

```sh
opensonar record 192.168.1.45 /mnt/ssd/ --head 0 --head 1 --range 30 --split 10
```

- `OUT` is a file name (`.son`, or `.aris` for that family, is added) or a folder ending in `/`, where the
  file is named by the UTC start time.
- `--split MIN` starts a new numbered file (`_000`, `_001`, …) every MIN minutes.
- A power cut or a killed process does not ruin the file: the `.son` index is saved every 10 s while
  recording, so the file opens with the pings up to the last save; `.aris` files are read frame by frame
  anyway. Checked with `kill -9` in the middle of a recording, for both.
- `--duration S` and `--pings N` stop it; so do Ctrl+C and SIGTERM (`systemctl stop`), which close the
  file properly.
- `--aris` for a sonar of the .aris family (`--system-type N` if its beacon is not heard).

To record every time the computer starts, set the sonar IP and options in `/etc/default/opensonar-record`,
then `sudo systemctl enable --now opensonar-record`. If the sonar is not on the network yet, it tries
again every 5 s. Record on a USB SSD rather than the SD card. It conflicts with `opensonar-server`
(only one program can drive the sonar).

## Control from the surface

Run the service on the vehicle, open to its network (it has no authentication: keep it on the vehicle
network):

```sh
opensonar server --bind 0.0.0.0            # or OPENSONAR_ARGS="--bind 0.0.0.0" in /etc/default/opensonar-server
```

Then, on the topside computer:

- **graphical interface:** `opensonar gui --host <vehicle IP>`. Recordings are written on the vehicle,
  in the service's folder (`/var/lib/opensonar` for the systemd unit); MP4 video is made on the topside.
  The vehicle only forwards the raw pings and the topside makes the images (a Raspberry Pi 4 made
  ~1.6 images/s with 4.2.2, before the faster image code; not measured again yet). `--server-images` makes them on the vehicle instead.
- **web page:** `opensonar web --data /var/lib/opensonar` on the vehicle, then `http://<vehicle IP>:9450/`
  in a browser: connect, heads, range, start/stop, record, notes, and download of the recordings.
- **scripts:** `opensonar ctl --address tcp://<vehicle IP>:4545 status`, or `opensonar.client` in Python
  (docs/SERVER.md).

## BlueOS extension

`blueos/Dockerfile` packs the service and the web page. It uses the host network (multicast discovery of
the sonar, and ports 4545/4546 for a topside `opensonar gui --host blueos.local`) and keeps the
recordings in `/usr/blueos/extensions/opensonar`. The page appears in the BlueOS sidebar.

Build and publish for the Raspberry Pi 4/5 (arm64) and Pi 3 (arm/v7) from the repository root:

```sh
docker buildx build --platform linux/arm64,linux/arm/v7 -f blueos/Dockerfile \
    -t <docker user>/blueos-opensonar:4.2.2 --push .
```

In BlueOS: **Extensions → Installed → +**, identifier `<docker user>/blueos-opensonar`, tag `4.2.2`, and
the permissions from the `permissions` label of the Dockerfile. Without BlueOS, the same image runs with
`docker run -d --network host -v /srv/opensonar:/data <image>`.

Checked: the image built for arm64 and run under emulation connects to a sonar emulator, records through
the web page and serves the file for download; `install-embedded.sh` installs and records in an arm64
Debian bookworm container. Not yet checked on a real Raspberry Pi or a real BlueOS.
