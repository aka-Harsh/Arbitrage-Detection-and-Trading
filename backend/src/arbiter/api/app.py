"""FastAPI application for the dashboard. See ``docs/api.md``.

``/metrics`` is reserved: the runtime mounts Prometheus there.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from arbiter.api.routes.rest import make_router
from arbiter.api.routes.state import ApiState
from arbiter.api.routes.ws import make_ws_router
from arbiter.api.services import ApiServices


def create_app(services: ApiServices) -> FastAPI:
    """Build the dashboard API around ``services``.

    The bus consumers and the 2-second overview tick start with the app's
    lifespan, so run it under uvicorn or ``with TestClient(app)``.
    """
    state = ApiState(services)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        tasks = state.start()
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            for task in tasks:
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    app = FastAPI(title="Arbiter API", version=services.version, lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=services.config.api.cors_origins,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.include_router(make_router(state))
    app.include_router(make_ws_router(state))
    app.state.api_state = state
    return app
