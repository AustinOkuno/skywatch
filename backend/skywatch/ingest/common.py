"""Small helpers shared by the source adapters (clocks, number coercion)."""

from __future__ import annotations

import math
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

Clock = Callable[[], datetime]
"""Returns the current time as a timezone-aware UTC datetime."""

Sleep = Callable[[float], Awaitable[None]]
"""``asyncio.sleep``-compatible coroutine function (injectable for tests)."""


def utc_now() -> datetime:
    return datetime.now(UTC)


def opt_float(value: object) -> float | None:
    """Coerce a JSON number to float. ``None`` stays ``None``.

    Raises ``TypeError``/``ValueError`` for anything that is not a finite number
    (including ``bool``, which is an ``int`` subclass in Python).
    """
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise TypeError(f"expected number, got {type(value).__name__}")
    f = float(value)
    if not math.isfinite(f):
        raise ValueError("non-finite number")
    return f


def opt_str(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(f"expected string, got {type(value).__name__}")
    value = value.strip()
    return value or None
