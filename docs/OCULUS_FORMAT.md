# `.oculus` recordings

Read by `opensonar.formats.oculus` and opened with `opensonar.open("file.oculus")`. Read-only, one head
whose pings are `Frame`s, like `.aris` and `.ddf`.

**Checked:** log version 2, ping messages 0x23 version 2, 8-bit images without per-row gain, 256 beams
(60° and 130° fans), against 8 real recordings. **Not checked:** other messages, 16-bit images, images
with a gain value per row (refused with `OculusError`); the left/right sign of the bearings on a scene
with a known layout.

## Container
An SQLite 3 database.

| Table | Use |
|---|---|
| `dataSources` | `dataSourceName`: the model name |
| `dataSourceProperties` | `serialNumber` |
| `data` | one row per ping, in `entryId` order: `timestamp` (ms since 1970, UTC), `payload` |
| `metadata` | `logVersion` (2), `currentTimeZone`, application name and version (not used) |

`payload` is either the message itself (it starts with `SO`) or a u32 size followed by a zlib stream of
the message.

## Ping message (little-endian)
| Offset | Type | Field |
|---:|---|---|
| 0 | u16 | `0x4F53` (`SO`) |
| 6 | u16 | message id, 0x23 |
| 8 | u16 | message version, 2 |
| 10 | u32 | size after the 16-byte header |
| 16 | 73 bytes | fire settings (mode, flags, range, gain, sound speed, salinity…; not used) |
| 89 | u32, u32 | ping id, status |
| 97 | f64 × 8 | frequency (Hz), temperature, pressure, heading, pitch, roll, **sound speed used**, ping start time |
| 161 | u8 | data size: 0 = 8-bit |
| 162 | f64 | **range resolution** (m per row) |
| 170 | u16, u16 | **rows (ranges), beams** |
| 190 | u32 × 3 | **image offset**, image size (= rows × beams for 8-bit without gain), message size |
| 202 | i16 × beams | **bearings**, 0.01°, increasing |
| image offset | u8 × rows × beams | intensities, row-major: one row of every beam per range |

## Geometry
- range of row *i* = *i* × range resolution;
- beam angles from the bearings table (may be unevenly spaced), column 0 = the most negative.

## Time
`data.timestamp` is UTC in ms; the stored local time zone is not needed.

## Writing
`OculusWriter` writes the pings of a live sonar ([`OCULUS_LIVE.md`](OCULUS_LIVE.md)) with these tables
(`dataSources`, `dataSourceProperties`, `data`, `metadata` with `logVersion` 2), each ping message zlib-compressed.
opensonar reads them back; other programs have not been checked.
