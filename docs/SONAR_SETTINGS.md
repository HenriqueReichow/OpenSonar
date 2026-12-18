# Sonar settings: IP address, sound speed, ping interval, trigger, status

P900/M900 sonars (raw-signal family). Everything here works from the GUI, the command line, the service
(any client) and Python. The messages are in [`PROTOCOL.md`](PROTOCOL.md) §4.

## Changing the sonar's IP address

The sonar keeps its IP in its own memory. From the factory it is `192.168.1.45/24` with its DHCP server on.
A new address is **written now but used only after a power cycle** (power off for at least 10 s).

**Before changing it**, write down the new address: a sonar on an address that no computer can reach can
only be found again from a computer put on that subnet (or with a factory reset sent while it is still
reachable). Change it with nothing else driving the sonar, and the vehicle's own network in mind:

- on a shared ROV/BlueOS network, turn the sonar's **DHCP server off** (`--dhcp-server off`), or it hands out
  addresses to the other devices;
- the computer must also have an address in the new subnet (`opensonar network` only sets
  `192.168.1.10/24` and `169.254.10.10/16`; add another one to the card for a different subnet).

### Command line
```sh
opensonar ip 192.168.1.45                                   # shows the stored settings
opensonar ip 192.168.1.45 --set 192.168.2.45 --mask 255.255.255.0 --dhcp-server off
opensonar ip 192.168.1.45 --set 192.168.2.45 --gateway 192.168.2.1
opensonar ip 192.168.1.45 --dhcp                            # get its address from a DHCP server instead
opensonar ip 192.168.2.45 --factory-reset                   # every user setting back to factory: 192.168.1.45
```
Then power the sonar off for 10 s, on again, and `opensonar discover` (or `--hint 192.168.2.45` if it is on a
subnet the computer does not have).

### Graphical interface
Connect to the sonar, then **Sonar IP settings…** (Connection panel): address mode (static or DHCP), address,
mask, gateway and the sonar's DHCP server, checked before anything is sent. **Save to sonar** writes them;
**Revert to factory (192.168.1.45)** resets every setting of the sonar. Both ask for the power cycle in the
status bar.

### Service (any client) and Python
| `cmd` | Arguments | Result |
|---|---|---|
| `sonar_network` | — | `network`: `ip`, `mask`, `gateway`, `dhcp_client`, `dhcp_server`, multicast |
| `set_sonar_network` | `ip`, `mask`, `gateway`, `dhcp_client`, `dhcp_server`, `multicast`, `multicast_port` (all optional: missing = keep) | `network`, `restart_required` |
| `revert_factory` | — | `network`, `restart_required` |

```python
import opensonar
s = opensonar.open("192.168.1.45")
print(s.network_settings())
s.set_network_settings(ip="192.168.2.45", mask="255.255.255.0", dhcp_server=False)
```
The service has no authentication: whoever reaches port 4545 can change the sonar's address. Bind it to
`127.0.0.1` (the default) unless the vehicle network is trusted. The web page does not offer these commands.

## Sound speed and water type

The sound speed sets the range of every sample, so it must match the water: about **1480 m/s fresh** and
**1540 m/s salt** (the presets), or a measured value.

- GUI: **Acquisition → Sound speed** (preset or value).
- Command line / service: `opensonar ctl sound_speed 0 1500` (or `0 freshwater`), or `sound_speed` with `value` = m/s,
  `"freshwater"` or `"saltwater"`.
- Python: `head.adjust_sound_speed(1500)`, `head.adjust_fluid_type("freshwater")`.

**`.aris` family:** only the water type, `freshwater`, `brackish` or `saltwater` (0/15/35 ppt): the sonar
works out the sound speed from it and its own temperature (`opensonar ctl sound_speed 0 saltwater`).

**`.oculus` family:** a sound speed in m/s, or the water type (salinity in ppt) for the sonar to work it
out; also `frequency` (`low`/`high`) and `ping_rate` instead of the ping interval ([`OCULUS_LIVE.md`](OCULUS_LIVE.md)).

For a recording, the images can be made again with another sound speed without changing the file:
`image` command with `sound_speed` (replay only).

## Ping interval

Time between pings of a head in ms; `0` = as fast as the sonar can (default). A longer interval saves power
and data. GUI: **Acquisition → Ping interval**; command line: `opensonar ctl ping_interval 0 200`; service:
`ping_interval` (`head`, `value`); Python:
`head.adjust_ping_interval(ms)`.

## External trigger

For sonars that report a trigger line (others refuse unless `force` is set). Command line:
`opensonar ctl trigger input 10`, `opensonar ctl trigger output end_tx`, `opensonar ctl trigger disable`.

| Mode | What it does | Service (`trigger`) |
|---|---|---|
| input | each ping waits for an external pulse, plus `delay_ms` (0–100) | `mode: "input", delay_ms` |
| output | the sonar sends a pulse at an event: `start_tx`, `end_tx` or `end_acq` | `mode: "output", event` |
| off | free running | `mode: "disable"` |

## Temperature and status

`sonar_status` (service), **Sonar Info** (GUI) and the web page show the internal temperature and the trigger
state (`opensonar ctl sonar_status`). The service reads them on connection and every 5 s while pinging, only on sonars with a temperature
sensor; `status` returns the last values in `hw_status`. The GUI marks it in red from 55 °C.

## Range profile

The nearest (`first`) or strongest (`max`) echo above a threshold along every beam: a 1D contour of the scene
(seafloor, a wall), drawn over the image with **Display → Range profile overlay**. Service: `range_profile`
(`head`, `threshold`, `start_range`, `mode`); Python: `head.range_profile(ping, threshold=1000, mode="first")`.

## Image options

The `image` command also takes `res_policy` (`auto`, `high`, `medium`, `low`, `off`), `range_resolution`
(m), `xy_size` (`[width, height]`, aspect kept), `clipping_threshold` and `noise_threshold` (0–1). Left out,
the images are exactly as before.
