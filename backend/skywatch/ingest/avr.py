"""AVR / raw hex adapter (dump1090 / readsb TCP port 30002).

The AVR format is the Beast feed's text cousin: one raw Mode S frame per
line, as hex, framed by a prefix character and a ``;``::

    *8D4840D6202CC371C32CE0576098;              plain frame
    @0000003A5B1C8D4840D6202CC371C32CE0576098;  12 hex digits of 12 MHz MLAT
                                                counter, then the frame

Frames are 14 hex digits (56-bit short) or 28 (112-bit long). Decoding is
shared with the Beast adapter (:class:`~skywatch.ingest.adsb.AdsbDecoder`).

``stream()`` yields one :class:`RawMessage` per line with the stripped line as
the payload, so a recording holds exactly what the receiver sent. Short frames
(DF11 all-call replies etc. are most of the traffic and carry nothing the
decoder uses) are counted in ``short_frames`` and not yielded; malformed lines
are yielded so that ``parse()`` counts them in ``parse_errors``. The MLAT
counter is not a wall clock and is ignored; ``observed_at`` is the receive time.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass

from skywatch.ingest import modes
from skywatch.ingest.adsb import AdsbDecoder
from skywatch.ingest.base import RawMessage
from skywatch.ingest.common import Clock, utc_now

#: Longest line we accept; a real AVR line is at most 42 characters.
MAX_LINE_BYTES = 256

_LINE = re.compile(r"(?:\*|@(?P<mlat>[0-9A-Fa-f]{12}))(?P<hex>[0-9A-Fa-f]+);")


@dataclass(frozen=True, slots=True)
class AvrFrame:
    data: bytes
    mlat_ticks: int | None  # 12 MHz counter from ``@`` lines, else None


def parse_avr_line(line: str) -> AvrFrame:
    """Parse one AVR line (surrounding whitespace allowed). Raises ``ValueError``."""
    m = _LINE.fullmatch(line.strip())
    if m is None:
        raise ValueError("not an AVR line")
    data = bytes.fromhex(m["hex"])
    if len(data) not in (modes.SHORT_FRAME_BYTES, modes.LONG_FRAME_BYTES):
        raise ValueError(f"AVR frame of {len(data)} bytes")
    mlat = m["mlat"]
    return AvrFrame(data, int(mlat, 16) if mlat is not None else None)


class AvrSource(AdsbDecoder):
    """Reads AVR lines from a TCP port and decodes ADS-B into observations."""

    def __init__(
        self,
        host: str,
        port: int = 30002,
        *,
        receiver: tuple[float, float] | None = None,
        max_range_km: float = 600.0,
        pair_window_s: float = 10.0,
        local_ref_max_age_s: float = 60.0,
        state_ttl_s: float = 300.0,
        max_aircraft: int = 10_000,
        idle_timeout_s: float = 120.0,
        connect_timeout_s: float = 10.0,
        clock: Clock = utc_now,
        name: str = "avr",
    ) -> None:
        super().__init__(
            name=name,
            receiver=receiver,
            max_range_km=max_range_km,
            pair_window_s=pair_window_s,
            local_ref_max_age_s=local_ref_max_age_s,
            state_ttl_s=state_ttl_s,
            max_aircraft=max_aircraft,
        )
        self.host = host
        self.port = port
        self._idle_timeout = idle_timeout_s
        self._connect_timeout = connect_timeout_s
        self._clock = clock
        self.short_frames = 0
        self.oversize_lines = 0

    # ------------------------------------------------------------------ stream

    async def stream(self) -> AsyncIterator[RawMessage]:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port, limit=MAX_LINE_BYTES),
            timeout=self._connect_timeout,
        )
        try:
            while True:
                try:
                    # A silent socket is treated as dead so the supervisor reconnects.
                    line = await asyncio.wait_for(reader.readline(), timeout=self._idle_timeout)
                except ValueError:
                    # Line over the limit: asyncio dropped it; keep reading.
                    self.oversize_lines += 1
                    continue
                if not line:
                    return  # EOF
                text = line.decode("ascii", "replace").strip()
                if not text:
                    continue
                with contextlib.suppress(ValueError):
                    if len(parse_avr_line(text).data) == modes.SHORT_FRAME_BYTES:
                        self.short_frames += 1
                        continue
                yield RawMessage(source=self.name, received_at=self._clock(), payload=text)
        finally:
            writer.close()
            with contextlib.suppress(ConnectionError, OSError):
                await writer.wait_closed()

    # ------------------------------------------------------------------- parse

    def _frame(self, payload: object) -> bytes | None:
        if not isinstance(payload, str):
            raise TypeError("AVR payload must be a string")
        data = parse_avr_line(payload).data
        return data if len(data) == modes.LONG_FRAME_BYTES else None
