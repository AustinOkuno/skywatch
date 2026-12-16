"""OpenSky Network REST adapter (``GET /api/states/all`` polled with a bounding box).

Docs: https://openskynetwork.github.io/opensky-api/rest.html

Each poll yields one :class:`RawMessage` whose payload is the full JSON response,
so a recording can be re-parsed later. :meth:`OpenSkySource.parse` turns every
state vector into an :class:`Observation`. OpenSky already reports SI units
(metres, m/s), so no conversion is needed here.

State vector indices::

    0 icao24  1 callsign  2 origin_country  3 time_position  4 last_contact
    5 longitude  6 latitude  7 baro_altitude  8 on_ground  9 velocity
    10 true_track  11 vertical_rate  12 sensors  13 geo_altitude  14 squawk
    15 spi  16 position_source  (17 category, only with ``extended=1``)
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx

from skywatch.ingest.base import RawMessage
from skywatch.ingest.common import Clock, Sleep, opt_float, opt_str, utc_now
from skywatch.models import EntityKind, Observation

log = logging.getLogger(__name__)

OPENSKY_API_URL = "https://opensky-network.org/api/states/all"
OPENSKY_TOKEN_URL = (
    "https://auth.opensky-network.org/auth/realms/opensky-network/protocol/openid-connect/token"
)
RETRY_AFTER_HEADER = "X-Rate-Limit-Retry-After-Seconds"
REMAINING_HEADER = "X-Rate-Limit-Remaining"
# Daily /states/* credit quotas (docs, "API Credits", checked 2026-12-16).
ANONYMOUS_DAILY_CREDITS = 400
STANDARD_DAILY_CREDITS = 4_000
# Default poll for a registered client: 2,880 calls/day for a 1-credit bbox,
# 72 % of the 4,000 quota, so a 24/7 run never reaches zero.
DEFAULT_POLL_SECONDS = 30.0
# Below this many credits, slow down to LOW_CREDIT_POLL_SECONDS instead of
# spending the rest and going dark until the refill.
DEFAULT_CREDIT_RESERVE = 200
LOW_CREDIT_POLL_SECONDS = 300.0
# Refresh the token a little before it actually expires.
TOKEN_EXPIRY_MARGIN_S = 30.0

_MIN_ROW_LEN = 17
# A whole-world states/all response is a few MB; a Texas bbox ~100 kB. Anything
# far larger is a broken or hostile upstream: stop reading instead of buffering it.
MAX_RESPONSE_BYTES = 16 * 1024 * 1024


def credit_cost(bbox: tuple[float, float, float, float]) -> int:
    """Credits one ``/states/all`` call costs for ``bbox`` (docs table).

    Area is latitude range x longitude range in square degrees: <= 25 -> 1,
    25-100 -> 2, 100-400 -> 3, larger -> 4.
    """
    min_lat, min_lon, max_lat, max_lon = bbox
    area = abs(max_lat - min_lat) * abs(max_lon - min_lon)
    if area <= 25:
        return 1
    if area <= 100:
        return 2
    if area <= 400:
        return 3
    return 4


def min_poll_seconds(cost: int, daily_credits: int) -> float:
    """Shortest poll interval that fits ``daily_credits`` over 24 hours."""
    return 86_400.0 * cost / daily_credits


def next_poll_delay(
    remaining: int | None,
    *,
    poll_seconds: float,
    reserve: int,
    low_credit_poll_seconds: float = LOW_CREDIT_POLL_SECONDS,
) -> float:
    """Delay before the next poll given the ``X-Rate-Limit-Remaining`` balance.

    Unknown balance -> the normal interval. At or below ``reserve`` -> the slow
    interval, so the map keeps updating (slowly) instead of hitting zero and
    waiting out a 429 until the daily refill.
    """
    if remaining is not None and remaining <= reserve:
        return max(poll_seconds, low_credit_poll_seconds)
    return poll_seconds


class OpenSkyError(RuntimeError):
    """Raised for unrecoverable responses (auth failures, bad JSON)."""


@dataclass(slots=True)
class _Token:
    value: str
    expires_at: float  # monotonic seconds


class OpenSkySource:
    """Polls OpenSky ``states/all`` for a bounding box.

    ``bbox`` is ``(min_lat, min_lon, max_lat, max_lon)`` as produced by
    :attr:`skywatch.config.Settings.opensky_bbox_tuple`. Without credentials the
    anonymous (heavily rate-limited) API is used.
    """

    def __init__(
        self,
        bbox: tuple[float, float, float, float],
        *,
        poll_seconds: float = DEFAULT_POLL_SECONDS,
        client_id: str = "",
        client_secret: str = "",
        daily_credits: int | None = None,
        credit_reserve: int = DEFAULT_CREDIT_RESERVE,
        client: httpx.AsyncClient | None = None,
        api_url: str = OPENSKY_API_URL,
        token_url: str = OPENSKY_TOKEN_URL,
        request_timeout_s: float = 20.0,
        max_response_bytes: int = MAX_RESPONSE_BYTES,
        sleep: Sleep = asyncio.sleep,
        clock: Clock = utc_now,
        monotonic: Callable[[], float] = time.monotonic,
        name: str = "opensky",
    ) -> None:
        self.name = name
        self.bbox = bbox
        self._client_id = client_id
        self._client_secret = client_secret
        self.credit_cost = credit_cost(bbox)
        if daily_credits is None:
            daily_credits = (
                STANDARD_DAILY_CREDITS if self.authenticated else ANONYMOUS_DAILY_CREDITS
            )
        self.daily_credits = daily_credits
        floor = min_poll_seconds(self.credit_cost, daily_credits)
        self.requested_poll_seconds = poll_seconds
        self.poll_seconds = max(poll_seconds, floor)
        self.credit_reserve = credit_reserve
        # Last X-Rate-Limit-Remaining seen (None until the API reports one).
        self.credits_remaining: int | None = None
        self._client = client
        self._api_url = api_url
        self._token_url = token_url
        self._timeout = request_timeout_s
        self._max_response_bytes = max_response_bytes
        self._sleep = sleep
        self._clock = clock
        self._monotonic = monotonic
        self._token: _Token | None = None
        self.parse_errors = 0
        self.token_requests = 0

    @property
    def authenticated(self) -> bool:
        return bool(self._client_id and self._client_secret)

    # ------------------------------------------------------------------ stream

    async def stream(self) -> AsyncIterator[RawMessage]:
        # Warn here, not in __init__: replay builds parse-only instances.
        if self.requested_poll_seconds < self.poll_seconds:
            log.warning(
                "opensky poll %.0fs would spend %d credits/day (quota %d); polling every %.0fs",
                self.requested_poll_seconds,
                int(86_400 / self.requested_poll_seconds) * self.credit_cost,
                self.daily_credits,
                self.poll_seconds,
            )
        if self._client is not None:
            async for msg in self._poll_forever(self._client):
                yield msg
            return
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            async for msg in self._poll_forever(client):
                yield msg

    async def _poll_forever(self, client: httpx.AsyncClient) -> AsyncIterator[RawMessage]:
        while True:
            resp = await self._fetch(client)
            if resp.status_code == 429:
                wait = self._retry_after(resp)
                log.warning("opensky rate limited; retrying in %.0fs", wait)
                await self._sleep(wait)
                continue
            resp.raise_for_status()
            try:
                payload = resp.json()
            except ValueError as exc:
                raise OpenSkyError("states/all returned invalid JSON") from exc
            self._note_remaining(resp)
            yield RawMessage(source=self.name, received_at=self._clock(), payload=payload)
            delay = next_poll_delay(
                self.credits_remaining, poll_seconds=self.poll_seconds, reserve=self.credit_reserve
            )
            if delay > self.poll_seconds:
                log.warning(
                    "opensky credits low (%s left); polling every %.0fs until refill",
                    self.credits_remaining,
                    delay,
                )
            await self._sleep(delay)

    def _note_remaining(self, resp: httpx.Response) -> None:
        raw = resp.headers.get(REMAINING_HEADER)
        if raw is None:
            return
        try:
            self.credits_remaining = int(raw.strip())
        except ValueError:
            log.debug("ignoring non-integer %s header", REMAINING_HEADER)

    def _params(self) -> dict[str, str]:
        min_lat, min_lon, max_lat, max_lon = self.bbox
        return {
            "lamin": str(min_lat),
            "lomin": str(min_lon),
            "lamax": str(max_lat),
            "lomax": str(max_lon),
            "extended": "1",
        }

    async def _fetch(self, client: httpx.AsyncClient) -> httpx.Response:
        headers: dict[str, str] = {}
        if self.authenticated:
            headers["Authorization"] = f"Bearer {await self._get_token(client)}"
        resp = await self._get_bounded(client, headers)
        if resp.status_code == 401 and self.authenticated:
            # Token revoked or expired early: refresh once and retry.
            self._token = None
            headers["Authorization"] = f"Bearer {await self._get_token(client)}"
            resp = await self._get_bounded(client, headers)
        return resp

    async def _get_bounded(
        self, client: httpx.AsyncClient, headers: dict[str, str]
    ) -> httpx.Response:
        """GET states/all, reading at most ``max_response_bytes`` (decoded) of body."""
        request = client.build_request("GET", self._api_url, params=self._params(), headers=headers)
        resp = await client.send(request, stream=True)
        limit = self._max_response_bytes
        try:
            declared = resp.headers.get("content-length", "")
            if declared.isdigit() and int(declared) > limit:
                raise OpenSkyError(f"states/all response too large ({declared} bytes)")
            body = bytearray()
            async for chunk in resp.aiter_bytes():  # decompressed: bounds gzip bombs too
                body += chunk
                if len(body) > limit:
                    raise OpenSkyError(f"states/all response larger than {limit} bytes")
        finally:
            await resp.aclose()
        # Body is already decoded: drop the headers that describe the wire encoding.
        kept = [
            (k, v)
            for k, v in resp.headers.multi_items()
            if k.lower() not in ("content-encoding", "content-length", "transfer-encoding")
        ]
        return httpx.Response(resp.status_code, headers=kept, content=bytes(body), request=request)

    async def _get_token(self, client: httpx.AsyncClient) -> str:
        now = self._monotonic()
        if self._token is not None and now < self._token.expires_at:
            return self._token.value
        self.token_requests += 1
        resp = await client.post(
            self._token_url,
            data={
                "grant_type": "client_credentials",
                "client_id": self._client_id,
                "client_secret": self._client_secret,
            },
        )
        if resp.status_code != 200:
            # Never include the response body: it may echo the client id.
            raise OpenSkyError(f"token request failed with HTTP {resp.status_code}")
        try:
            body = resp.json()
            token = body["access_token"]
            expires_in = float(body.get("expires_in", 300))
        except (ValueError, KeyError, TypeError) as exc:
            raise OpenSkyError("token response malformed") from exc
        if not isinstance(token, str) or not token:
            raise OpenSkyError("token response malformed")
        lifetime = max(expires_in - TOKEN_EXPIRY_MARGIN_S, expires_in / 2)
        self._token = _Token(value=token, expires_at=now + lifetime)
        return token

    def _retry_after(self, resp: httpx.Response) -> float:
        raw = resp.headers.get(RETRY_AFTER_HEADER)
        try:
            wait = float(raw) if raw is not None else self.poll_seconds
        except ValueError:
            wait = self.poll_seconds
        return max(wait, 1.0)

    # ------------------------------------------------------------------- parse

    def parse(self, msg: RawMessage) -> Iterable[Observation]:
        payload = msg.payload
        if not isinstance(payload, dict):
            self.parse_errors += 1
            return []
        states = payload.get("states")
        if states is None:  # OpenSky returns null when the bbox is empty
            return []
        if not isinstance(states, list):
            self.parse_errors += 1
            return []
        out: list[Observation] = []
        for row in states:
            try:
                obs = self._parse_row(row, msg.received_at)
            except (TypeError, ValueError, IndexError, OverflowError, OSError):
                # pydantic.ValidationError is a ValueError subclass.
                self.parse_errors += 1
                continue
            if obs is not None:
                out.append(obs)
        return out

    def _parse_row(self, row: Any, received_at: datetime) -> Observation | None:
        if not isinstance(row, list) or len(row) < _MIN_ROW_LEN:
            raise ValueError("state vector too short")
        icao24 = opt_str(row[0])
        if icao24 is None:
            raise ValueError("missing icao24")
        lon = opt_float(row[5])
        lat = opt_float(row[6])
        if lat is None or lon is None:
            return None  # no position yet: normal, not an error
        ts = opt_float(row[3])
        if ts is None:
            ts = opt_float(row[4])
        if ts is None:
            raise ValueError("no timestamp")
        altitude = opt_float(row[7])
        if altitude is None:
            altitude = opt_float(row[13])
        on_ground = row[8]
        if on_ground is not None and not isinstance(on_ground, bool):
            raise TypeError("on_ground must be bool")
        return Observation(
            source=self.name,
            kind=EntityKind.AIRCRAFT,
            entity_id=icao24,
            observed_at=datetime.fromtimestamp(ts, UTC),
            received_at=received_at,
            lat=lat,
            lon=lon,
            altitude_m=altitude,
            speed_mps=opt_float(row[9]),
            heading_deg=opt_float(row[10]),
            vertical_rate_mps=opt_float(row[11]),
            callsign=opt_str(row[1]),
            on_ground=on_ground,
        )
