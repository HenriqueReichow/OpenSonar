# Current status (v4.2.2)

## Done
- **`.son` reader** (`son.py`): revisions 7, 10, 13 and 14 (`SON_FORMAT.md`).
- **Images** (`image.py`, `IMAGING.md`): R-Theta and XY, for heads with and without per-transducer
  orientation; geometric map and per-head tables cached per configuration and range (~0.02 s per
  ping on a desktop PC; the delta codec is vectorised).
- **Network protocol** (`PROTOCOL.md`) and **native driver** (`net.py`): discovery, connection,
  range/gain/TVG, pings (plain, I/Q, compressed), clock correction.
- **Emulator** (`tools/sonar_emulator.py`): the driver renders images identical to the source `.son`.
- **API** (`sdk.py`, `API.md`): `opensonar.open(source)` for `.son`, `ip[:port]` or discovery.
- **Writing** (`writer.py`): rev 14 `.son`; the index is saved every 10 s while recording, so a file that
  is never closed (power cut, `kill -9`) still opens up to the last save.
- **Viewer** (`viewer.py`, `process.py`) and **CLI** (`export`, `live`, `discover`, `server`, `ctl`,
  `gui`, `network`).
- **Service** (`server.py`, `client.py`, `SERVER.md`): ZeroMQ REP 4545 / PUB 4546, recording,
  `opensonar ctl`, `examples/subscriber.py`.
- **Embedded use** (`EMBEDDED.md`): install without the GUI (`packaging/install-embedded.sh`, checked on
  arm64 Debian), `opensonar record` with split files and a boot unit, `opensonar web` with live MJPEG video
  (`/stream.mjpg`, images made by the page from the raw pings) and its unit, `gui --host`, the ROS 2 node
  in a container (`ros2/Dockerfile`, checked on x86 with the emulator and built for arm64), and a
  BlueOS extension image (`blueos/`, arm64 under emulation). On a real Raspberry Pi 4 (2026-12-16): offline
  install, boot units, a live P900/M900 forwarded to the topside `gui --host` over Ethernet. Not yet on BlueOS.
- **GUI** (`gui.py`, `display.py`, `GUI.md`, `DISPLAY.md`): discovery, connection, playback, heads side
  by side, settings, colour mapping, cursor/ruler, recording in several formats, event marks.
- **Formats**: `.son`, MP4, NPY, NPZ, PNG, TIFF with `index.csv`.
- **Time** (`SYNC.md`): corrected UTC everywhere, also with a sonar clock in 1970.
- **Packages** (`packaging/`, `INSTALL.md`): .deb (Ubuntu 22.04/24.04) and AppImage, validated on the
  real PC.
- **ROS 2, stage 1** (`ros2/`): `opensonar_msgs` and `opensonar_ros/sonar_node`, tested with the real
  sonar.
- **Common `Frame` layer** (`frame.py`): beamformed intensities on a range × beam angle grid; every
  family ends up there, and the XY fan is built from any frame.
- **`.aris` recordings** (`formats/aris.py`, `ARIS_FORMAT.md`): read and write, per-lens beam angles;
  checked on the published sample recording.
- **`.aris` live driver** (`aris_net.py`, `ARIS_LIVE.md`) and its **emulator** (`tools/aris_emulator.py`):
  beacon discovery, protobuf commands, frame parts and reordering, valid-settings rules, the service as
  the only client, PING every second, automatic reconnection, busy sonar refused.
- **`.ddf` recordings** (`formats/ddf.py`, `DDF_FORMAT.md`): version 3 read, lens beam model, UTC times,
  14° vertical aperture; checked on public recordings.
- **`.oculus` recordings** (`formats/oculus.py`, `OCULUS_FORMAT.md`): SQLite log, version-2 ping messages,
  8-bit images, bearings table; checked on 8 real recordings.
- **`.glf` recordings** (`formats/glf.py`, `GLF_FORMAT.md`): ZIP log, image records of versions 2 and 3,
  range step from the sample rate; checked on 9 real recordings.
- **Integration**: the GUI (type selector, free/busy in discovery, no-frames notice), service,
  export and ROS 2 (`BeamFrame` topic, optional simulator imaging-sonar output) work with every family.
- **Network profile**: 192.168.1.10/24 + 169.254.10.10/16 on the same card; ufw rules for UDP 56124
  and 56125 when ufw is active.
- **Review 2026-12-14**: every recording of every format opens (first and last ping, XY and R-Theta);
  export to every output format; GUI playback of every format; ROS 2 node with every file format, the
  P900 and .aris emulators and a real two-head recording; packages in clean Ubuntu 22.04 and 24.04.
- **Performance and hardening review (PR #1, 2026-12-17)**: live P900-130 fw 6262 (no window in the ping),
  vectorised delta codec, cached image tables (XY output unchanged, checked on every format), ping queues
  bounded to 16, GUI no longer waits on the service, web page input checks, malformed `.glf`/`.ddf`,
  ROS 2 stamps (`tests/test_hardening.py`).
- **Sonar settings (PR #5, 2026-12-18)**: sonar IP address and factory reset (`opensonar ip`, GUI, service),
  sound speed / water type, ping interval, external trigger, temperature status, range profile, image
  options, discovery that also finds sonars on other subnets (`SONAR_SETTINGS.md`). Checked by the
  author on a real P900-130; images unchanged when the options are not used.
- **Reconnection (2026-12-18)**: a live P900/M900 that drops reconnects by itself (settings applied again,
  recording into the same file); `.aris` salinity (fresh/brackish/salt) settable; `.aris` refuses the
  P900/M900-only network settings with a clear error (`tests/test_reconnect.py`).
- **Live `.oculus` (2026-12-18)**: driver with discovery, range/gain/frequency/ping rate/sound speed/
  salinity, reconnection, raw recording to `.oculus`, emulator; service, GUI, web page and
  `opensonar record --oculus` (`OCULUS_LIVE.md`). Only against the emulator so far. `.ddf` and `.glf`
  stay file-only: no public protocol for their live sonars.
- **Tests**: 185 + 2 skipped (`PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest -q tests` when ROS 2 is sourced).

## Real sonar (M900/2250-130, 2026-10-13/14)
Discovery, connection (6 heads), range/gain/TVG, recording at the full rate (~19 pings/s with two
heads), through the driver, the service, the GUI and ROS 2. Only tested in a bucket so far (noise).

## Open
- **Images with real echoes** (FURG tank).
- **`.aris` on a real sonar**: driver, timing rules and beam orientation so far only against the emulator
  and the sample recording.
- **`.ddf`**: version 4, 48 beams and the long-range lens have no sample files; the `reverse` flag of
  the file header is not interpreted; beam left/right not checked on a known scene.
- **`.oculus`**: 16-bit images and per-row gain have no samples; left/right of the bearings not checked.
- **`.glf`**: compressed ranges have no samples; left/right of the bearings not checked; the recording PC clock is taken as is.
- 3D reconstruction: vehicle pose per frame, using `vertical_fov` (known for `.ddf`, not for `.aris`).
- ROS 2 stage 2: ProjectedSonarImage, live parameters, services, TF, replay `/clock`, RViz,
  launch_testing.
- The multicast ping path and the status/trigger messages (`PROTOCOL.md` §9).
- DP900-90 R-Theta (0.989): likely rounding at the boundaries between its 4 sectors.
- Revisions 8, 9, 11 and 12 and real I/Q signals have no samples.
