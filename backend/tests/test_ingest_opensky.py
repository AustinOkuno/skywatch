import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from skywatch.ingest.base import RawMessage
from skywatch.ingest.opensky import (
    OPENSKY_API_URL,
    OPENSKY_TOKEN_URL,
    OpenSkyError,
    OpenSkySource,
    credit_cost,
    next_poll_delay,
)
from skywatch.models import EntityKind

FIXTURE = Path(__file__).parent / "fixtures" / "ingest" / "opensky_states.json"
T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
RECV = datetime(2026, 12, 1, 12, 0, 5, tzinfo=UTC)
BBOX = (27.0, -100.5, 31.0, -96.0)


def load() -> RawMessage:
    return RawMessage(source="opensky", received_at=RECV, payload=json.loads(FIXTURE.read_text()))


def test_parse_fixture() -> None:
    src = OpenSkySource(BBOX)
    obs = {o.entity_id: o for o in src.parse(load())}
    assert set(obs) == {"a1b2c3", "c3d4e5", "d4e5f6"}
    # short row, string lat, lat 95, no timestamp, non-list row
    assert src.parse_errors == 5

    a = obs["a1b2c3"]
    assert a.kind is EntityKind.AIRCRAFT
    assert a.source == "opensky"
    assert a.callsign == "SWA1234"
    assert a.observed_at == T0
    assert a.received_at == RECV
    assert (a.lat, a.lon) == (29.53, -98.47)
    assert a.altitude_m == 3048.0  # baro preferred over geo
    assert a.speed_mps == 128.6
    assert a.heading_deg == 271.0
    assert a.vertical_rate_mps == -2.5
    assert a.on_ground is False

    c = obs["c3d4e5"]
    assert c.observed_at == datetime(2026, 12, 1, 11, 59, 58, tzinfo=UTC)  # last_contact
    assert c.altitude_m == 4500.0  # geo fallback
    assert c.callsign is None

    d = obs["d4e5f6"]
    assert d.on_ground is True
    assert d.altitude_m is None


def test_parse_empty_and_garbage() -> None:
    src = OpenSkySource(BBOX)
    assert list(src.parse(RawMessage("opensky", RECV, {"time": 1, "states": None}))) == []
    assert src.parse_errors == 0
    assert list(src.parse(RawMessage("opensky", RECV, "nope"))) == []
    assert list(src.parse(RawMessage("opensky", RECV, {"states": 3}))) == []
    assert src.parse_errors == 2


class FakeClock:
    def __init__(self) -> None:
        self.t = 1000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.t

    async def sleep(self, s: float) -> None:
        self.sleeps.append(s)


class Server:
    """httpx.MockTransport handler scripting OpenSky + its token endpoint."""

    def __init__(self, api_responses: list[httpx.Response] | None = None) -> None:
        self.api_responses = api_responses or []
        self.token_calls: list[dict[str, str]] = []
        self.api_calls: list[httpx.Request] = []
        self.token_seq = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if str(request.url) == OPENSKY_TOKEN_URL:
            form = dict(x.split("=", 1) for x in request.content.decode().split("&"))
            self.token_calls.append(form)
            self.token_seq += 1
            return httpx.Response(
                200, json={"access_token": f"tok{self.token_seq}", "expires_in": 1800}
            )
        assert str(request.url).startswith(OPENSKY_API_URL)
        self.api_calls.append(request)
        if self.api_responses:
            return self.api_responses.pop(0)
        return httpx.Response(200, json={"time": 1, "states": []})


def make(
    server: Server, clock: FakeClock, *, auth: bool = True
) -> tuple[OpenSkySource, httpx.AsyncClient]:
    client = httpx.AsyncClient(transport=httpx.MockTransport(server))
    src = OpenSkySource(
        BBOX,
        poll_seconds=15,
        daily_credits=100_000,  # quota floor below 15 s: tests see the raw interval
        client_id="id" if auth else "",
        client_secret="s3cret" if auth else "",
        client=client,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        clock=lambda: RECV,
    )
    return src, client


async def take(src: OpenSkySource, n: int) -> list[RawMessage]:
    out: list[RawMessage] = []
    agen = src.stream()
    async for m in agen:
        out.append(m)
        if len(out) == n:
            break
    await agen.aclose()  # type: ignore[attr-defined]
    return out


async def test_token_cached_until_expiry() -> None:
    server, clock = Server(), FakeClock()
    src, client = make(server, clock)
    msgs = await take(src, 3)
    assert len(msgs) == 3
    assert msgs[0].payload == {"time": 1, "states": []}
    assert msgs[0].received_at == RECV
    assert len(server.token_calls) == 1
    assert server.token_calls[0]["grant_type"] == "client_credentials"
    assert server.token_calls[0]["client_id"] == "id"
    req = server.api_calls[0]
    assert req.headers["Authorization"] == "Bearer tok1"
    assert req.url.params["lamin"] == "27.0"
    assert req.url.params["lomax"] == "-96.0"
    assert clock.sleeps[:2] == [15, 15]

    clock.t += 1800  # past expiry (minus margin)
    await take(src, 1)
    assert len(server.token_calls) == 2
    assert server.api_calls[-1].headers["Authorization"] == "Bearer tok2"
    await client.aclose()


async def test_anonymous_sends_no_token() -> None:
    server, clock = Server(), FakeClock()
    src, client = make(server, clock, auth=False)
    await take(src, 2)
    assert server.token_calls == []
    assert "Authorization" not in server.api_calls[0].headers
    await client.aclose()


async def test_429_honors_retry_after_header() -> None:
    server = Server(
        [
            httpx.Response(429, headers={"X-Rate-Limit-Retry-After-Seconds": "37"}),
            httpx.Response(429),  # header missing -> poll interval
        ]
    )
    clock = FakeClock()
    src, client = make(server, clock)
    msgs = await take(src, 1)
    assert len(msgs) == 1
    assert clock.sleeps == [37.0, 15.0]
    assert len(server.api_calls) == 3
    await client.aclose()


async def test_401_refreshes_token_once() -> None:
    server = Server([httpx.Response(401)])
    clock = FakeClock()
    src, client = make(server, clock)
    await take(src, 1)
    assert len(server.token_calls) == 2
    assert server.api_calls[1].headers["Authorization"] == "Bearer tok2"
    await client.aclose()


async def test_server_error_raises_for_supervisor() -> None:
    server = Server([httpx.Response(503)])
    clock = FakeClock()
    src, client = make(server, clock, auth=False)
    with pytest.raises(httpx.HTTPStatusError):
        await take(src, 1)
    await client.aclose()


async def test_token_failure_does_not_leak_secret() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="bad client s3cret")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    clock = FakeClock()
    src = OpenSkySource(
        BBOX, client_id="id", client_secret="s3cret", client=client, sleep=clock.sleep
    )
    with pytest.raises(OpenSkyError) as exc_info:
        await take(src, 1)
    assert "s3cret" not in str(exc_info.value)
    await client.aclose()


async def test_oversized_response_is_refused() -> None:
    big = {"time": 1, "states": [["abc123"] + [None] * 16] * 2000}
    server = Server([httpx.Response(200, json=big)])
    src, client = make(server, FakeClock(), auth=False)
    src._max_response_bytes = 10_000
    with pytest.raises(OpenSkyError, match="too large"):
        await take(src, 1)
    await client.aclose()


async def test_oversized_chunked_response_is_refused() -> None:
    async def chunks() -> AsyncIterator[bytes]:
        yield b'{"time": 1, "states": ['
        for _ in range(100):
            yield b"[" + b"0," * 200 + b"0],"
        yield b"[]]}"

    server = Server([httpx.Response(200, content=chunks())])  # no Content-Length
    src, client = make(server, FakeClock(), auth=False)
    src._max_response_bytes = 10_000
    with pytest.raises(OpenSkyError, match="larger than"):
        await take(src, 1)
    await client.aclose()


async def test_gzip_response_is_decoded_once() -> None:
    import gzip
    import json as _json

    body = gzip.compress(_json.dumps({"time": 1, "states": []}).encode())
    resp = httpx.Response(200, content=body, headers={"Content-Encoding": "gzip"})
    src, client = make(Server([resp]), FakeClock(), auth=False)
    (msg,) = await take(src, 1)
    assert msg.payload == {"time": 1, "states": []}
    await client.aclose()


# ---------------------------------------------------------------- credit budget


def test_credit_cost_follows_docs_table() -> None:
    assert credit_cost(BBOX) == 1  # default Texas bbox: 4 x 4.5 = 18 sq deg
    assert credit_cost((0.0, 0.0, 5.0, 5.0)) == 1  # exactly 25
    assert credit_cost((0.0, 0.0, 5.0, 5.1)) == 2
    assert credit_cost((0.0, 0.0, 10.0, 10.0)) == 2
    assert credit_cost((0.0, 0.0, 20.0, 20.0)) == 3
    assert credit_cost((-90.0, -180.0, 90.0, 180.0)) == 4
    assert credit_cost((31.0, -96.0, 27.0, -100.5)) == 1  # swapped corners


def test_default_poll_fits_standard_quota() -> None:
    src = OpenSkySource(BBOX, client_id="id", client_secret="s")
    assert src.poll_seconds == 30.0
    assert 86_400 / src.poll_seconds * src.credit_cost <= 0.75 * src.daily_credits


async def test_poll_raised_to_quota_floor(caplog: pytest.LogCaptureFixture) -> None:
    authed = OpenSkySource(BBOX, poll_seconds=15, client_id="id", client_secret="s")
    assert authed.daily_credits == 4_000
    assert authed.poll_seconds == pytest.approx(21.6)
    assert caplog.text == ""  # parse-only instances (replay) stay quiet
    server, clock = Server(), FakeClock()
    src, client = make(server, clock)
    src.requested_poll_seconds = 10  # as if configured below the floor
    await take(src, 1)
    assert "8640 credits/day" in caplog.text
    await client.aclose()
    anon = OpenSkySource(BBOX, poll_seconds=15)
    assert anon.daily_credits == 400
    assert anon.poll_seconds == pytest.approx(216.0)
    feeder = OpenSkySource(
        BBOX, poll_seconds=15, client_id="i", client_secret="s", daily_credits=8_000
    )
    assert feeder.poll_seconds == 15


def test_next_poll_delay() -> None:
    assert next_poll_delay(None, poll_seconds=30, reserve=200) == 30
    assert next_poll_delay(201, poll_seconds=30, reserve=200) == 30
    assert next_poll_delay(200, poll_seconds=30, reserve=200) == 300
    assert next_poll_delay(0, poll_seconds=600, reserve=200) == 600


async def test_low_remaining_credits_slow_polling() -> None:
    server = Server(
        [
            httpx.Response(200, json={"states": []}, headers={"X-Rate-Limit-Remaining": "3999"}),
            httpx.Response(200, json={"states": []}, headers={"X-Rate-Limit-Remaining": "150"}),
            httpx.Response(200, json={"states": []}, headers={"X-Rate-Limit-Remaining": "junk"}),
        ]
    )
    clock = FakeClock()
    src, client = make(server, clock)
    await take(src, 3)
    assert src.credits_remaining == 150  # unparseable header keeps the last value
    assert clock.sleeps[:2] == [15, 300]
    await client.aclose()
