"""FastAPI application: REST + WebSocket API over the live tracking service.

The contract is documented in ``docs/API.md``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Annotated, Any

from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi import Path as PathParam
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from starlette.websockets import WebSocketState

from skywatch import __version__
from skywatch.api.limits import BodySizeLimit
from skywatch.config import Settings, get_settings
from skywatch.coverage import ReceiverCoverage
from skywatch.ingest.registry import build_sources
from skywatch.integrity.rules import RulesConfig
from skywatch.models import EntityKind
from skywatch.observability import AppMetrics, readiness
from skywatch.replay.recorder import Recorder
from skywatch.schemas import Alert, Geofence, GeofenceCreate, HistoryPoint, SourceHealth, Track
from skywatch.service import ServiceConfig, TrackingService
from skywatch.store import init_db
from skywatch.store.repository import Repository, make_engine

log = logging.getLogger(__name__)

# Postgres ``integer`` primary keys: a larger path id would be a DB error (500).
MAX_DB_ID = 2**31 - 1
WS_TRY_AGAIN_LATER = 1013
WS_MESSAGE_TOO_BIG = 1009


def load_rules(path: str) -> RulesConfig:
    return RulesConfig.model_validate_json(Path(path).read_text()) if path else RulesConfig()


def load_seed_geofences(path: str) -> list[GeofenceCreate]:
    if not path or not Path(path).exists():
        return []
    items = json.loads(Path(path).read_text())
    return [GeofenceCreate.model_validate({k: v for k, v in i.items() if k != "id"}) for i in items]


async def seed_geofences(repo: Repository, path: str) -> int:
    """Create the example geofences on first start (when none exist)."""
    if await repo.list_geofences():
        return 0
    seeds = load_seed_geofences(path)
    for body in seeds:
        await repo.create_geofence(body)
    return len(seeds)


async def build_service(settings: Settings) -> TrackingService:
    """Create the engine, schema, sources and service from settings."""
    engine = make_engine(settings.database_url)
    await init_db(engine)
    rules = load_rules(settings.rules_file)
    repo = Repository(engine)
    await seed_geofences(repo, settings.seed_geofences_file)
    recorder = Recorder(settings.record_dir) if settings.record_dir else None
    return TrackingService(
        repo,
        build_sources(settings),
        config=ServiceConfig(rules=rules, retention=timedelta(hours=settings.retention_hours)),
        recorder=recorder,
        coverage=build_coverage(settings),
    )


def build_coverage(settings: Settings) -> ReceiverCoverage | None:
    """Coverage stats when ``RECEIVER_LAT/LON`` are set (and valid), else None."""
    try:
        location = settings.receiver_location
    except ValueError:
        return None  # half set: the receiver sources report this as disabled
    return ReceiverCoverage(location) if location is not None else None


def create_app(
    settings: Settings | None = None,
    service_factory: Callable[[Settings], Any] | None = None,
    *,
    start_service: bool = True,
) -> FastAPI:
    """Build the app. Tests pass a ``service_factory`` and may skip ``start()``."""
    settings = settings or get_settings()
    factory = service_factory or build_service
    # Per-app registry (not prometheus_client's global one): several apps can
    # live in one process (tests) without duplicate-registration errors.
    metrics = AppMetrics(lambda: getattr(app.state, "service", None))

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        service: TrackingService = await factory(settings)
        app.state.service = service
        metrics.attach(service)
        if start_service:
            await service.start()
        try:
            yield
        finally:
            if start_service:
                await service.stop()

    app = FastAPI(title="SkyWatch", version=__version__, lifespan=lifespan)
    app.state.metrics = metrics
    app.add_middleware(BodySizeLimit, max_bytes=settings.max_request_body_bytes)
    origins = [o.strip() for o in settings.cors_origins.split(",") if o.strip()]
    if origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            # No cookies or auth headers are used: never let a (possibly
            # wildcard) origin list make credentialed cross-site requests.
            allow_credentials=False,
            allow_methods=["GET", "POST", "DELETE"],
            allow_headers=["Content-Type"],
        )

    def svc(request: Request) -> TrackingService:
        service: TrackingService = request.app.state.service
        return service

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    @app.get("/readyz")
    async def readyz(request: Request) -> JSONResponse:
        ready, details = await readiness(svc(request))
        return JSONResponse(details, status_code=200 if ready else 503)

    @app.get("/metrics", include_in_schema=False)
    async def prometheus_metrics() -> Response:
        return Response(generate_latest(metrics.registry), media_type=CONTENT_TYPE_LATEST)

    @app.get("/api/tracks", response_model=list[Track])
    async def list_tracks(request: Request, kind: EntityKind | None = None) -> list[Track]:
        return svc(request).current_tracks(kind)

    @app.get("/api/tracks/{track_key}/history", response_model=list[HistoryPoint])
    async def track_history(
        request: Request,
        track_key: Annotated[str, PathParam(min_length=3, max_length=128)],
        minutes: Annotated[float, Query(gt=0, le=24 * 60)] = 30,
    ) -> list[HistoryPoint]:
        service = svc(request)
        since = service.clock() - timedelta(minutes=minutes)
        return await service.repo.get_history(track_key, since)

    @app.get("/api/geofences", response_model=list[Geofence])
    async def list_geofences(request: Request) -> list[Geofence]:
        return await svc(request).repo.list_geofences()

    @app.post("/api/geofences", response_model=Geofence, status_code=201)
    async def create_geofence(request: Request, body: GeofenceCreate) -> Geofence:
        service = svc(request)
        if len(await service.repo.list_geofences()) >= settings.max_geofences:
            raise HTTPException(409, f"geofence limit reached ({settings.max_geofences})")
        fence = await service.repo.create_geofence(body)
        service.fence_changed(fence)
        return fence

    @app.delete("/api/geofences/{geofence_id}", status_code=204)
    async def delete_geofence(
        request: Request, geofence_id: Annotated[int, PathParam(ge=1, le=MAX_DB_ID)]
    ) -> None:
        service = svc(request)
        if not await service.repo.delete_geofence(geofence_id):
            raise HTTPException(404, "geofence not found")
        service.fence_removed(geofence_id)

    @app.get("/api/alerts", response_model=list[Alert])
    async def list_alerts(
        request: Request, limit: Annotated[int, Query(ge=1, le=1000)] = 100
    ) -> list[Alert]:
        return await svc(request).repo.list_alerts(limit)

    @app.get("/api/sources", response_model=list[SourceHealth])
    async def list_sources(request: Request) -> list[SourceHealth]:
        return [SourceHealth.model_validate(h.to_dict()) for h in svc(request).source_health()]

    @app.get("/api/health/summary")
    async def health_summary(request: Request) -> dict[str, Any]:
        service = svc(request)
        ready, details = await readiness(service)
        return {**service.health_summary(), "ready": ready, "checks": details["checks"]}

    @app.get("/api/stats")
    async def stats(request: Request) -> dict[str, Any]:
        service = svc(request)
        return {"now": service.clock().isoformat(), **service.stats()}

    @app.get("/api/receiver/coverage")
    async def receiver_coverage(request: Request) -> dict[str, Any]:
        service = svc(request)
        if service.coverage is None:
            raise HTTPException(404, "no receiver configured (set RECEIVER_LAT and RECEIVER_LON)")
        return service.coverage.snapshot(service.clock())

    @app.websocket("/ws/live")
    async def live(ws: WebSocket) -> None:
        service: TrackingService = ws.app.state.service
        broadcaster = service.broadcaster
        if broadcaster.client_count >= settings.ws_max_clients:
            # Before accept(): the handshake is refused (HTTP 403) at no cost.
            broadcaster.rejected_clients += 1
            await ws.close(code=WS_TRY_AGAIN_LATER, reason="too many clients")
            return
        queue = broadcaster.subscribe()  # no await since the check: no race
        try:
            await ws.accept()
            sender = asyncio.create_task(_send_live(ws, service, queue))
            reader = asyncio.create_task(_drain_client(ws, settings.ws_max_message_bytes))
            try:
                await asyncio.wait({sender, reader}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in (sender, reader):
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await task
        finally:
            broadcaster.unsubscribe(queue)
            if ws.client_state == WebSocketState.CONNECTED:
                with contextlib.suppress(Exception):
                    await ws.close()

    return app


async def _send_live(
    ws: WebSocket, service: TrackingService, queue: asyncio.Queue[dict[str, Any]]
) -> None:
    """Snapshot + source health, then every broadcast message until dropped."""
    with contextlib.suppress(WebSocketDisconnect):
        await ws.send_json(
            {
                "type": "snapshot",
                "tracks": [t.model_dump(mode="json") for t in service.current_tracks()],
            }
        )
        for h in service.source_health():
            await ws.send_json({"type": "source", "source": h.to_dict()})
        while True:
            message = await queue.get()
            if message.get("type") == "_dropped":
                await ws.close(code=WS_TRY_AGAIN_LATER, reason="client too slow")
                return
            await ws.send_json(message)


async def _drain_client(ws: WebSocket, max_bytes: int) -> None:
    """Read (and discard) what the client sends; close on an oversized frame.

    The protocol is server-push only. Reading keeps inbound frames from piling
    up in the server's buffers and notices a disconnect immediately.
    """
    while True:
        message = await ws.receive()
        if message["type"] == "websocket.disconnect":
            return
        text = message.get("text")
        data = message.get("bytes")
        size = len(text.encode()) if isinstance(text, str) else len(data or b"")
        if size > max_bytes:
            await ws.close(code=WS_MESSAGE_TOO_BIG, reason="message too big")
            return


def __getattr__(name: str) -> FastAPI:
    # ``uvicorn skywatch.api.app:app`` builds the app lazily so importing this
    # module (e.g. in tests) doesn't read settings or touch the database.
    if name == "app":
        return create_app()
    raise AttributeError(name)
