"""FastAPI application factory for the OpenAI-compatible gateway."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI

from app.auth import ApiKeyMiddleware
from app.routes import create_proxy_router, create_router, reject_unauthorized
from app.session_routes import create_session_router
from app.settings import Settings
from app.state import create_app_state
from app.tracing import configure_tracing

logger = logging.getLogger(__name__)


def create_app() -> FastAPI:
    """Assemble the FastAPI application and wire lifespan-managed resources."""

    settings = Settings.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        """Create and tear down shared clients and publishers."""

        state = create_app_state(settings)
        app.state.gateway_state = state
        await state.loki.start()
        await state.monitor.start()

        try:
            yield

        finally:
            # Detached backend drains still write to the session store and hold
            # backend connections, so they are awaited before anything they use
            # is torn down.
            await state.tasks.close(timeout=settings.drain_timeout_sec)
            await state.monitor.stop()
            await state.loki.stop()
            await state.session_tracker.close()
            await state.session_store.close()
            await state.http.aclose()

    application = FastAPI(title="OpenAI Compatible Gateway", lifespan=lifespan)
    configure_tracing(application, settings)
    # Tracing wraps the whole middleware stack, so a refused request still gets
    # its one server span with the 401, and nothing deeper.
    application.add_middleware(
        ApiKeyMiddleware,
        keys=settings.api_keys,
        on_reject=reject_unauthorized,
    )
    if not settings.api_keys:
        logger.warning("GATEWAY_API_KEYS is empty: every gateway route is open without a key")
    application.include_router(create_router())
    application.include_router(create_session_router())
    # Last: it claims every path the routers above did not.
    application.include_router(create_proxy_router())

    return application


app = create_app()
