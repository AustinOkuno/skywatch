"""Beast binary adapter (dump1090 / readsb TCP port 30005).

The Beast format carries raw Mode S frames, so SkyWatch decodes ADS-B itself
(:mod:`skywatch.ingest.modes`) instead of trusting the receiver's decoder as
the SBS adapter does. Each frame on the wire is::

    0x1A  type  mlat_timestamp(6 bytes)  signal(1 byte)  payload

with ``type`` ``'1'`` (Mode A/C, 2-byte payload), ``'2'`` (Mode S short,
7 bytes) or ``'3'`` (Mode S long, 14 bytes). Any ``0x1A`` byte inside the
timestamp, signal or payload is sent twice (``0x1A 0x1A``); a single ``0x1A``
always starts a new frame, which is how the parser resynchronises after
garbage or a cut-off frame.

``stream()`` yields one :class:`RawMessage` per long frame with payload
``{"hex": "<28 hex digits>", "signal": 0-255}`` (JSON-compatible, so it can be
recorded). The 12 MHz MLAT counter is not a wall clock and is not kept.

``parse()`` (shared with the AVR adapter, :mod:`skywatch.ingest.adsb`) drops
frames with a bad CRC (counted in ``parse_errors``), keeps bounded, expiring
per-aircraft state and emits an :class:`Observation` whenever an airborne
position resolves (pair, last position, or receiver location).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass

from skywatch.ingest.adsb import AdsbDecoder
from skywatch.ingest.base import RawMessage
from skywatch.ingest.common import Clock, utc_now

log = logging.getLogger(__name__)

ESC = 0x1A
_HEADER_BYTES = 7  # 6-byte MLAT timestamp + 1-byte signal
_PAYLOAD_BYTES = {ord("1"): 2, ord("2"): 7, ord("3"): 14}


@dataclass(frozen=True, slots=True)
class BeastFrame:
    kind: str  # "1" Mode A/C, "2" Mode S short, "3" Mode S long
    mlat_ticks: int
    signal: int
    data: bytes


class BeastParser:
    """Incremental Beast decoder: ``feed(bytes)`` returns the complete frames.

    Pure (no I/O). Handles frames split across reads, ``0x1A`` escaping, and
    resynchronises on garbage, unknown frame types and truncated frames.
    """

    def __init__(self) -> None:
        self._buf = bytearray()
        self.frames = 0
        self.resyncs = 0  # truncated frames / unknown types skipped
        self.skipped_bytes = 0

    def feed(self, data: bytes) -> list[BeastFrame]:
        self._buf += data
        out: list[BeastFrame] = []
        while (frame := self._next()) is not None:
            out.append(frame)
        return out

    def _drop(self, n: int) -> None:
        self.skipped_bytes += n
        del self._buf[:n]

    def _next(self) -> BeastFrame | None:
        buf = self._buf
        while True:
            start = buf.find(ESC)
            if start < 0:
                self._drop(len(buf))
                return None
            if start:
                self._drop(start)
            if len(buf) < 2:
                return None
            kind = buf[1]
            if kind == ESC:  # an escaped data byte: we joined mid-frame
                self._drop(2)
                continue
            size = _PAYLOAD_BYTES.get(kind)
            if size is None:
                self.resyncs += 1
                self._drop(1)
                continue
            need = _HEADER_BYTES + size
            body = bytearray()
            i = 2
            while len(body) < need:
                if i >= len(buf):
                    return None  # wait for more bytes
                b = buf[i]
                if b == ESC:
                    if i + 1 >= len(buf):
                        return None
                    if buf[i + 1] != ESC:
                        break  # unescaped 0x1A: a new frame starts; this one was cut
                    i += 1
                body.append(b)
                i += 1
            else:
                del buf[:i]
                self.frames += 1
                return BeastFrame(
                    kind=chr(kind),
                    mlat_ticks=int.from_bytes(body[:6], "big"),
                    signal=body[6],
                    data=bytes(body[_HEADER_BYTES:]),
                )
            self.resyncs += 1
            self._drop(i)


class BeastSource(AdsbDecoder):
    """Reads Beast frames from a TCP port and decodes ADS-B into observations."""

    def __init__(
        self,
        host: str,
        port: int = 30005,
        *,
        receiver: tuple[float, float] | None = None,
        max_range_km: float = 600.0,
        pair_window_s: float = 10.0,
        local_ref_max_age_s: float = 60.0,
        state_ttl_s: float = 300.0,
        max_aircraft: int = 10_000,
        idle_timeout_s: float = 120.0,
        connect_timeout_s: float = 10.0,
        read_size: int = 4096,
        clock: Clock = utc_now,
        name: str = "beast",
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
        self._read_size = read_size
        self._clock = clock
        self.framer = BeastParser()

    # ------------------------------------------------------------------ stream

    async def stream(self) -> AsyncIterator[RawMessage]:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port), timeout=self._connect_timeout
        )
        self.framer = BeastParser()  # never glue a partial frame onto a new connection
        try:
            while True:
                # A silent socket is treated as dead so the supervisor reconnects.
                chunk = await asyncio.wait_for(
                    reader.read(self._read_size), timeout=self._idle_timeout
                )
                if not chunk:
                    return  # EOF
                for frame in self.framer.feed(chunk):
                    if frame.kind == "3":
                        yield RawMessage(
                            source=self.name,
                            received_at=self._clock(),
                            payload={"hex": frame.data.hex().upper(), "signal": frame.signal},
                        )
        finally:
            writer.close()
            with contextlib.suppress(ConnectionError, OSError):
                await writer.wait_closed()

    # ------------------------------------------------------------------- parse

    def _frame(self, payload: object) -> bytes:
        if not isinstance(payload, dict) or not isinstance(payload["hex"], str):
            raise TypeError("beast payload must be {'hex': str, ...}")
        return bytes.fromhex(payload["hex"])
