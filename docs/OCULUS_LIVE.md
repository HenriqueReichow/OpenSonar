# Live `.oculus` sonars

Driver: `opensonar.oculus_net`; API: `opensonar.open(host, family="oculus")`; emulator:
`tools/oculus_emulator.py`. **Validated only against the emulator so far**, not against a real sonar.

## Transport
| What | How |
|---|---|
| Discovery | the sonar broadcasts a status message to UDP **52102** about once a second |
| Data | TCP **52100**, one connection both ways: settings go in (fire message), pings come out |
| Keepalive | none: once fired, the sonar pings by itself at the chosen rate. The driver treats **3 s without a message** (except in standby) as a lost connection |

Every message starts with a 16-byte little-endian header:

| Offset | Type | Field |
|---:|---|---|
| 0 | u16 | `0x4F53` (`SO`) |
| 2, 4 | u16, u16 | source and destination device (0) |
| 6 | u16 | message id |
| 8 | u16 | message version |
| 10 | u32 | payload size (after the header) |
| 14 | u16 | spare |

## Fire message (id 0x15, version 2, 89 bytes): the settings
| Offset | Type | Field |
|---:|---|---|
| 16 | u8 | frequency: 1 = low, 2 = high (dual-frequency heads) |
| 17 | u8 | ping rate: 0 normal (10 Hz), 1 high (15), 2 highest (40), 3 low (5), 4 lowest (2), 5 standby |
| 18 | u8 | network speed limit, 0xFF = link speed |
| 19 | u8 | gamma (127 = 0.5) |
| 20 | u8 | flags: 0x01 range in metres (else %), 0x02 16-bit data, 0x04 gain per row, 0x08 simple ping, 0x40 512 beams. The driver sends **0x09**: metres, 8-bit, no gain rows, the ping message below |
| 21 | f64 | range (m) |
| 29 | f64 | gain (%) |
| 37 | f64 | sound speed (m/s); **0 = the sonar works it out** from its temperature and the salinity |
| 45 | f64 | salinity (ppt; 0 fresh, 35 sea) |
| 53 | u32 | extended flags (0) |
| 57 | 32 bytes | reserved |

## Ping message (id 0x23, version 2)
The same message a `.oculus` file stores per ping, laid out in [`OCULUS_FORMAT.md`](OCULUS_FORMAT.md): it repeats
the fire settings, then ping id, frequency, temperature, the sound speed used, range resolution, rows and
beams, the bearing table and the 8-bit image. The frame time is the PC's UTC time on arrival (the sonar
only counts seconds since power-up).

## Status message (142 bytes)
| Offset | Type | Field |
|---:|---|---|
| 16 | u32 | serial number |
| 22 | u16 | part number → model (M370s, M750d, M1200d, M3000d and their MT/MD versions) |
| 52, 56 | u32, u32 | IP address and mask |
| 60 | u32 | IP of the connected client (0 = free) → `busy` in discovery |
| 70 | f64 | temperature |

## In opensonar
- Range, gain, frequency (`adjust_frequency("low"|"high")`), ping rate (`adjust_ping_rate`), sound
  speed (`adjust_sound_speed`, 0 = the sonar's) and salinity (`adjust_fluid_type("saltwater")` or ppt).
  The range is limited to the model's maximum at the chosen frequency when the status told the model.
  `adjust_tvg` → `ApiError`.
- One thread reads the pings whether or not anyone asks for them, keeping the last 30. When the
  connection drops, or nothing comes for 3 s, it reconnects every second and sends the current settings
  again; `warning` and `link_status()` say so, and the service keeps recording into the same file.
- Raw recording: **`.oculus`**, one compressed ping message per row, read back by opensonar
  (`opensonar record IP FILE --oculus`, or the service/GUI **Record → raw**). Whether the
  manufacturer's viewer opens these files has not been checked.
- Service: `connect` with `family: "oculus"`, `frequency` and `ping_rate` (`head`, `value`); discovery
  lists the sonars whose status is heard. GUI and web page: choose **.oculus sonar** before connecting.

## Emulator
```sh
python tools/oculus_emulator.py                  # synthetic target; or a .oculus file to replay
opensonar gui                                     # connect to 127.0.0.1 as ".oculus sonar"
```

## Checklist for the first real test
1. `opensonar discover`: the sonar appears with its model and serial (UDP 52102 open in the firewall).
2. Connect, check the image and that the range, gain and frequency change it.
3. Record ~1 min raw, open the `.oculus` back.
4. Unplug the cable ~5 s while recording: "reconnected" in the status bar, pings resume, one file.
5. Note the ping rate actually reached and the temperature in the ping messages.
