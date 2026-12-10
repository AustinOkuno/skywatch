"""FastAPI application factory."""

from fastapi import FastAPI

from skywatch import __version__


def create_app() -> FastAPI:
    app = FastAPI(title="SkyWatch", version=__version__)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    return app


app = create_app()
