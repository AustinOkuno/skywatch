"""Source adapter contract.

A source turns an upstream feed into raw messages and parses them into
:class:`~skywatch.models.Observation`. Keeping ``raw`` messages separate from the
parsed result is what makes record/replay possible: we record exactly what the
upstream sent and can re-run new parser or alerting logic against it later.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from skywatch.models import Observation


@dataclass(frozen=True, slots=True)
class RawMessage:
    """An upstream message exactly as received, plus receive time."""

    source: str
    received_at: datetime
    payload: Any  # JSON-compatible (dict/list/str)


class Source(Protocol):
    """Anything that can stream raw messages and parse them."""

    name: str

    def stream(self) -> AsyncIterator[RawMessage]:
        """Yield raw messages until the connection drops (then raise or return)."""
        ...

    def parse(self, msg: RawMessage) -> Iterable[Observation]:
        """Convert one raw message into zero or more observations. Never raises on bad data."""
        ...
