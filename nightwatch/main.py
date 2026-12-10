"""FastAPI application factory."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI

from . import compiler
from .api.routes import router
from .errors import register_exception_handlers
from .session import SessionStore
from .settings import get_settings

_PREWARM_TASK_ATTR = "_llm_prewarm_task"


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Warm the model in the background so the first night is not a cold start."""
    if get_settings().llm_prewarm:
        setattr(app.state, _PREWARM_TASK_ATTR, asyncio.create_task(compiler.prewarm()))
    try:
        yield
    finally:
        task = getattr(app.state, _PREWARM_TASK_ATTR, None)
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


def create_app() -> FastAPI:
    app = FastAPI(title="Night Watch", version="1.0.0", lifespan=lifespan)
    app.state.sessions = SessionStore()
    register_exception_handlers(app)
    app.include_router(router)
    return app


app = create_app()
