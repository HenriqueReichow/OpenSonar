# `.glf` recordings

Read by `opensonar.formats.glf` and opened with `opensonar.open("file.glf")`. Read-only, one head whose
pings are `Frame`s, like `.aris` and `.ddf`. The `.dat` log is held in memory.

**Checked:** image records of versions 2 (512 beams) and 3 (256 beams), against 9 real recordings; the
range step derived from the sample rate gives the 3 m set in the `.cfg`. **Not checked:** compressed
ranges (refused with `GlfError`), the left/right sign of the bearings on a scene with a known layout.

## Container
A ZIP archive with a `.cfg` (XML settings of the recording application), a `settings_*.xml` and one
`data_*.dat` log. Only the `.dat` is read. A log with only status records (no images) is refused.

## Records (little-endian)
Every record starts with a 21-byte header:

| Offset | Type | Field |
|---:|---|---|
| 0 | u8 | `*` (0x2A) |
| 1 | u8 | record version (1 or 2) |
| 2 | u32 | not used |
| 6 | f64 | **time**, s since 1970, from the recording PC clock |
| 14 | u8 | type: 0 = image, 3 = status |
| 15 | u16 | device id (used as the serial) |
| 17 | u16, u16 | node id, spare |

Non-image records are skipped to the next header of the same device.

### Image record, after the header
| Offset | Type | Field |
|---:|---|---|
| 21 | u16 | 1 |
| 23 | u16 | `0xEFEF` |
| 25 | u16 | image version, 2 or 3 |
| 27 | u32, u32 | range start, range end (samples) |
| 35 | u16 | range compression, 1 = none |
| 37 | u32, u32 | bearing start, bearing end |
| 45 | u16 | version 3 only, not used |
| next | u32 | compressed size |
| next | zlib | u8 image, (range end − range start) rows × beams, row-major |
| next | f64 × beams | **bearings**, rad, beam 0 first |
| next | 34 bytes | state flags u32, **sample rate** u32 (Hz), aperture f32, transmit time f64, ping flags u16, **sound speed** f32, gain i16, chirp u8, sonar type u8, platform u8, spare u8, end mark `0xDEDE` |

The log may end with a stray `DE DE`.

## Geometry
- range of row *i* = (range start + *i*) × sound speed / (2 × sample rate);
- columns are reversed so the angles increase, as for every `Frame`.

## Time
The record time is the recording PC clock as is; no correction is applied.
