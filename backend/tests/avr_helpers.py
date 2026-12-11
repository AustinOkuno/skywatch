"""Synthesize the AVR (port 30002) fixture from the Beast fixture's events.

``build_capture()`` regenerates ``tests/fixtures/ingest/avr_capture.txt`` byte
for byte; ``test_ingest_avr`` asserts that the committed file matches. The
frames are the same synthetic, CRC-correct ADS-B frames as the Beast capture
(fleet around downtown San Antonio, no real receiver location), written as
AVR lines with and without the ``@`` MLAT prefix, plus short frames and junk.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from tests.beast_helpers import Event, _events

FIXTURE = Path(__file__).parent / "fixtures" / "ingest" / "avr_capture.txt"

# The Riddle's identification example (ICAO 4840D6, callsign KLM1023).
RIDDLE_IDENT = "8D4840D6202CC371C32CE0576098"
SHORT_DF11 = "5D4840D6ABCDEF"

#: Lines that are not valid AVR: each one costs one parse error.
JUNK = (
    "garbage before sync",
    "*8D4840D6;",  # wrong length
    "*8D4840D6202CC371C32CE05760ZZ;",  # not hex
    "8D4840D6202CC371C32CE0576098;",  # no prefix
    "@0000003A5B8D4840D6202CC371C32CE0576098;",  # MLAT field too short
    "*8D4840D6202CC371C32CE0576098",  # no terminator
)


@dataclass(frozen=True)
class Line:
    t: float  # seconds after capture start
    text: str
    event: Event | None  # the long frame it carries, if any


def build_lines() -> list[Line]:
    events = _events()
    out: list[Line] = [
        Line(0.0, JUNK[0], None),
        Line(0.0, f"*{RIDDLE_IDENT};", None),
        Line(0.0, f"*{SHORT_DF11};", None),
    ]
    for n, ev in enumerate(events):
        hexframe = ev.frame.hex().upper()
        if n % 2:
            ticks = int(ev.t * 12_000_000) + 1000
            text = f"@{ticks:012X}{hexframe};"
        else:
            text = f"*{hexframe};"
        if n == 4:
            text = text.lower()  # some decoders write lowercase hex
        out.append(Line(ev.t, text, ev))
        if n % 7 == 3:
            out.append(Line(ev.t, f"@{n:012X}{SHORT_DF11};", None))
        if n % 9 == 5 and (n // 9) + 1 < len(JUNK):
            out.append(Line(ev.t, JUNK[(n // 9) + 1], None))
    return out


def build_capture() -> tuple[bytes, list[Line]]:
    lines = build_lines()
    # CRLF on some lines and a blank keepalive line, as seen from real feeds.
    body = "".join(ln.text + ("\r\n" if i % 5 == 0 else "\n") for i, ln in enumerate(lines))
    return (body + "\n").encode("ascii"), lines


if __name__ == "__main__":  # regenerate: python -m tests.avr_helpers
    data, _ = build_capture()
    FIXTURE.write_bytes(data)
    print(f"wrote {len(data)} bytes to {FIXTURE}")
