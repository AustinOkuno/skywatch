"""Shift every timestamp in a raw message by a constant offset.

Used to make an old recording look live. ``received_at`` *and* the timestamps
embedded in the upstream payload are shifted consistently, per source format:

- ``opensky``: ``time`` and each state's ``time_position`` / ``last_contact``
  (integer epoch seconds).
- ``aisstream``: ``MetaData.time_utc`` (``"2026-12-01 12:00:00.123456789 +0000 UTC"``,
  fractional digits preserved verbatim) and the PositionReport ``Timestamp``
  (UTC second-of-minute, 0-59; 60-63 are "not available" codes, left alone).
- ``sbs``: date/time generated and date/time logged (fields 7-10).
- ``beast``: nothing to shift. The payload (``{"hex", "signal"}``) holds a raw
  Mode S frame with no wall-clock time, so only ``received_at`` moves (as for
  any source without a payload rebaser).
- ``avr``: likewise; the ``@`` prefix carries a 12 MHz MLAT counter, not wall time.

The shift must be a whole number of seconds so integer epoch fields stay
integers and every timestamp moves by exactly the same amount. The input
message is never mutated. Malformed payloads never raise: only ``received_at``
is shifted and the payload is passed through.
"""

from __future__ import annotations

import copy
import logging
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from skywatch.ingest.aisstream import AISSTREAM_FORMAT_SOURCES
from skywatch.ingest.base import RawMessage

log = logging.getLogger(__name__)

PayloadRebaser = Callable[[Any, int], Any]


def _rebase_opensky(payload: Any, shift: int) -> Any:
    out = copy.deepcopy(payload)
    if isinstance(out.get("time"), int | float):
        out["time"] = out["time"] + shift
    for state in out.get("states") or []:
        for idx in (3, 4):  # time_position, last_contact
            if len(state) > idx and isinstance(state[idx], int | float):
                state[idx] = state[idx] + shift
    return out


_AIS_TIME = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})(\.\d+)?(.*)$")


def shift_ais_time(value: str, shift: int) -> str:
    m = _AIS_TIME.match(value)
    if not m:
        raise ValueError(f"unrecognised aisstream time_utc: {value!r}")
    base = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S") + timedelta(seconds=shift)
    return base.strftime("%Y-%m-%d %H:%M:%S") + (m.group(2) or "") + m.group(3)


def _rebase_marinecadastre(payload: Any, shift: int) -> Any:
    out = dict(payload)
    at = datetime.strptime(str(out["base_date_time"]).replace("T", " "), "%Y-%m-%d %H:%M:%S")
    out["base_date_time"] = (at + timedelta(seconds=shift)).strftime("%Y-%m-%d %H:%M:%S")
    return out


def _rebase_aisstream(payload: Any, shift: int) -> Any:
    out = copy.deepcopy(payload)
    meta = out.get("MetaData")
    if isinstance(meta, dict) and isinstance(meta.get("time_utc"), str):
        meta["time_utc"] = shift_ais_time(meta["time_utc"], shift)
    body = out.get("Message")
    if isinstance(body, dict):
        for inner in body.values():
            if isinstance(inner, dict):
                ts = inner.get("Timestamp")
                if isinstance(ts, int) and 0 <= ts < 60:
                    inner["Timestamp"] = (ts + shift) % 60
    return out


def _shift_sbs_pair(date_s: str, time_s: str, shift: int) -> tuple[str, str]:
    if not date_s or not time_s:
        return date_s, time_s
    whole, dot, frac = time_s.partition(".")
    base = datetime.strptime(f"{date_s} {whole}", "%Y/%m/%d %H:%M:%S") + timedelta(seconds=shift)
    return base.strftime("%Y/%m/%d"), base.strftime("%H:%M:%S") + dot + frac


def _rebase_sbs(payload: Any, shift: int) -> Any:
    if not isinstance(payload, str):
        raise TypeError("sbs payload must be a string")
    body = payload.rstrip("\r\n")
    tail = payload[len(body) :]
    fields = body.split(",")
    if len(fields) >= 10:
        fields[6], fields[7] = _shift_sbs_pair(fields[6], fields[7], shift)
        fields[8], fields[9] = _shift_sbs_pair(fields[8], fields[9], shift)
    return ",".join(fields) + tail


PAYLOAD_REBASERS: dict[str, PayloadRebaser] = {
    "opensky": _rebase_opensky,
    "aisstream": _rebase_aisstream,
    "openwaters": _rebase_aisstream,  # same wire format
    "marinecadastre": _rebase_marinecadastre,
    "sbs": _rebase_sbs,
}


def rebase_message(msg: RawMessage, shift: timedelta) -> RawMessage:
    """Return a copy of ``msg`` with all timestamps moved by ``shift`` (whole seconds)."""
    total = shift.total_seconds()
    if total != int(total):
        raise ValueError("rebase shift must be a whole number of seconds")
    secs = int(total)
    payload = msg.payload
    rebaser = PAYLOAD_REBASERS.get(msg.source)
    if rebaser is not None and secs:
        try:
            payload = rebaser(msg.payload, secs)
        except Exception as exc:  # never raise on bad data
            log.debug("could not rebase %s payload: %s", msg.source, exc)
            payload = msg.payload
    return RawMessage(
        source=msg.source,
        received_at=(msg.received_at + shift).astimezone(UTC),
        payload=payload,
    )


def payload_time(msg: RawMessage) -> datetime | None:
    """Best-effort upstream timestamp embedded in the payload (None if unknown).

    opensky: the response ``time``; aisstream: ``MetaData.time_utc``; sbs: the
    "date/time generated" fields. Used for latency / lateness diagnostics.
    """
    p = msg.payload
    try:
        if msg.source == "opensky" and isinstance(p, dict):
            return datetime.fromtimestamp(p["time"], UTC)
        if msg.source == "marinecadastre" and isinstance(p, dict):
            at = datetime.strptime(str(p["base_date_time"]).replace("T", " "), "%Y-%m-%d %H:%M:%S")
            return at.replace(tzinfo=UTC)
        if msg.source in AISSTREAM_FORMAT_SOURCES and isinstance(p, dict):
            m = _AIS_TIME.match(p["MetaData"]["time_utc"])
            if m:
                frac = (m.group(2) or ".0")[1:7].ljust(6, "0")
                base = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
                return base.replace(microsecond=int(frac), tzinfo=UTC)
        if msg.source == "sbs" and isinstance(p, str):
            f = p.strip().split(",")
            whole, _, frac = f[7].partition(".")
            base = datetime.strptime(f"{f[6]} {whole}", "%Y/%m/%d %H:%M:%S")
            return base.replace(microsecond=int((frac or "0")[:6].ljust(6, "0")), tzinfo=UTC)
    except (KeyError, IndexError, TypeError, ValueError, OverflowError):
        return None
    return None
