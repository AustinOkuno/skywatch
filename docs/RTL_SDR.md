# Running SkyWatch with your own ADS-B receiver (RTL-SDR)

Aircraft broadcast their position, altitude, speed and callsign on 1090 MHz
(ADS-B). A cheap USB software-defined radio plus a decoder program on a home
computer or Raspberry Pi can hear them directly, usually 150-250 NM out with
a good roof antenna. SkyWatch can read that receiver alongside OpenSky.

## 1. Hardware

| Part | Notes |
|---|---|
| RTL-SDR dongle | RTL-SDR Blog V4 (R828D tuner) or V3, FlightAware Pro Stick (Plus). Anything RTL2832U-based works with readsb. A "Plus" stick or a dongle with an external 1090 MHz filter + LNA helps a lot near cell towers or FM transmitters. |
| 1090 MHz antenna | A tuned 1090 MHz antenna (FlightAware 26" / 66 cm, or a home-made quarter-wave ground plane: 69 mm radials). The telescopic dipoles shipped with kits work for a first test. |
| Coax | As short as possible; loss at 1090 MHz is large. Put the antenna high with a clear view of the horizon. |
| Computer | Raspberry Pi 3/4/5 or any Linux box. A Pi 4 uses well under 20 % CPU for readsb. |

Range is line-of-sight: height and a clear horizon matter more than anything else.

## 2. Run the decoder (readsb or dump1090-fa)

[readsb](https://github.com/wiedehopf/readsb) is the actively maintained fork.
The usual install on Raspberry Pi OS / Debian is the wiedehopf install script
(see its README), or with Docker:

```bash
docker run -d --name readsb --device /dev/bus/usb \
  -p 30002:30002 -p 30003:30003 -p 30005:30005 \
  ghcr.io/sdr-enthusiasts/docker-readsb-protobuf:latest
```

Make sure network output is on. The relevant readsb options are:

```
--net --net-ro-port 30002 --net-sbs-port 30003 --net-bo-port 30005
```

(`dump1090-fa` uses the same default ports and option names.)

Check it works from the SkyWatch machine:

```bash
nc 192.168.1.50 30003 | head      # SBS: readable CSV lines starting with MSG
nc 192.168.1.50 30005 | xxd | head # Beast: binary, lots of 1a 33 ...
nc 192.168.1.50 30002 | head      # AVR: hex lines like *8D4840D6202CC371C32CE0576098;
```

readsb/dump1090 is the only thing talking to the USB stick; SkyWatch only
connects over TCP, so the receiver can be on another machine.

## 3. Point SkyWatch at it

In `.env` (never in the repo):

```bash
SKYWATCH_SOURCES=opensky,aisstream,beast   # or sbs / avr instead of beast
BEAST_HOST=192.168.1.50
BEAST_PORT=30005
# Optional, recommended for Beast: where your antenna is (see "Privacy" below)
RECEIVER_LAT=
RECEIVER_LON=
```

Or for the decoded text feed: `SBS_HOST=192.168.1.50`, `SBS_PORT=30003`; or for
the raw hex text feed: `AVR_HOST=192.168.1.50`, `AVR_PORT=30002`. Use one of
them for the same receiver, not several: every report would arrive twice with
slightly different receive times, so it would not be dropped as a duplicate.

The Sources panel in the UI shows `beast` as connected, its message count and
its `parse_errors` (frames that failed the CRC check or were malformed). If
`BEAST_HOST` is empty the source is listed as disabled with the reason.

To capture a session for later replay, set `RECORD_DIR` (or run
`skywatch record`): each Beast long frame is stored as
`{"hex": "8D4840D6...", "signal": 143}`; each AVR line is stored verbatim
(`"*8D4840D6...;"`).

## 4. SBS (30003), Beast (30005) or AVR (30002)?

| | SBS-1 / BaseStation (`sbs`) | Beast binary (`beast`) |
|---|---|---|
| What it carries | Text lines that readsb has already decoded (position, callsign, velocity in separate `MSG` types) | The raw Mode S frames, bit for bit |
| Decoding | Done by readsb | Done by SkyWatch (`skywatch/ingest/modes.py`): CRC-24, identification, CPR position, velocity |
| Error checking | Trust readsb | Every frame's 24-bit CRC is checked; failures are counted, not used |
| Signal strength | Not included | 1 byte per frame (kept in recordings) |
| Timestamps | Receiver *local* time, no zone (ignored; receive time used) | 12 MHz MLAT counter (not wall time; receive time used) |
| Replay value | Replays readsb's interpretation | Replays the raw radio data, so decoder fixes can be re-run on old recordings |
| Extras | — | MLAT-grade timestamps for future multilateration; Comm-B / short frames are visible to future features |

Pick **Beast** if you want SkyWatch to see and record exactly what the radio
heard; pick **SBS** for the simplest setup.

**AVR** (`avr`, port 30002) carries the same raw frames as Beast, as one hex
line per frame, and goes through the same decoder (same CRC check, same
per-aircraft state, same results; a test feeds both adapters the same frames
and compares). Use it when the decoder only offers port 30002, or when you
want to read a recording with your eyes. Accepted lines:

```
*8D4840D6202CC371C32CE0576098;              plain frame
@0000003A5B1C8D4840D6202CC371C32CE0576098;  12 hex digits of 12 MHz MLAT counter + frame
```

Upper- or lower-case hex, CRLF or LF. Short (56-bit) frames are skipped
before recording (counted as `short_frames` on the source object) because the
decoder only uses DF17/18 long frames. Anything else (no prefix, missing `;`,
wrong length, non-hex) counts as a `parse_errors`. Lines longer than 256 bytes
are dropped without dropping the connection. AVR has no signal level, and the
MLAT counter is not wall time, so the receive time is used as for Beast.

### What the Beast / AVR decoder handles (and doesn't)

- DF17 and DF18 (CF=0) ADS-B with a valid CRC. No bit-error correction.
- Identification (TC 1-4), airborne position (TC 9-18 barometric altitude in
  25 ft steps; TC 20-22 GNSS height), airborne velocity (TC 19 subtypes 1-2).
- Not decoded: surface positions (TC 5-8: aircraft on the ground are not shown),
  Gillham-coded altitudes (Q-bit 0, only used above 50,175 ft), airspeed
  velocity subtypes 3-4, Comm-B/short frames, MLAT.
- Positions (CPR): from an even/odd frame pair received within 10 s (global
  decode, discarded if the two frames fall in different longitude zones); without
  a pair, against the aircraft's last position (≤ 60 s old) or the receiver
  location. Receiver-relative decoding assumes the aircraft is within 180 NM of
  the antenna; a later global decode corrects it if not. With a receiver
  location set, positions farther than 600 km are dropped.

The decoder follows Junzi Sun, *The 1090 Megahertz Riddle*
(https://mode-s.org/1090mhz/) and is tested against the book's worked examples.

## 5. Coverage statistics (range per bearing)

With `RECEIVER_LAT` / `RECEIVER_LON` set, SkyWatch keeps a polar range plot of
what your antenna hears (`skywatch/coverage.py`, pure logic): for each 10°
bearing sector the farthest position decoded from `sbs`, `beast` or `avr`, and
the receiver's message and position rates over the last 60 s.

- REST: `GET /api/receiver/coverage` (format in `docs/API.md`; 404 without a
  receiver location).
- Prometheus: `skywatch_receiver_max_range_meters{sector="0".."350"}`,
  `skywatch_receiver_range_max_meters`, `skywatch_receiver_rate_per_second{kind}`,
  `skywatch_receiver_events_total{kind}`.

Reading it: a short sector usually means something blocks that direction
(roof, trees, hill) rather than no traffic, especially when neighbouring sectors
reach 300+ km. Typical figures for a decent roof antenna are 250-400 km at
airliner altitudes. Records are kept since startup; positions over 600 km are
ignored (`ignored_far`) so a bad decode or spoofed position never sets a record.
OpenSky and AIS data are not counted. Replaying a receiver recording with the
location set rebuilds the plot.

The endpoint and metrics never include the receiver location, but a full
polar plot (record positions all around) outlines roughly where the antenna is.
Don't expose the API publicly if that matters to you.

## 6. Privacy: your receiver location

`RECEIVER_LAT` / `RECEIVER_LON` are your home's coordinates. They are only ever
read from the environment (or your local, git-ignored `.env`):

- Never commit them, paste them into issues, or put them in fixtures. Test
  fixtures use a public reference point (downtown San Antonio).
- Rounding to 2 decimals (~1 km) is plenty for CPR decoding: the reference only
  has to be within 180 NM.
- The location is optional. Without it the first position of each aircraft waits
  for an even/odd pair (normally under a second).
- Recordings do not contain the receiver location, but they do show what your
  antenna can hear. Treat a long recording like a coarse location hint before
  sharing it.
