"""FastAPI application factory."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from ..config import ControllerSettings
from . import api, audit, directives, security
from .background import BackgroundLoops
from .db import init_engine

log = logging.getLogger("pdci.controller")

STATIC_DIR = Path(__file__).parent / "static"


def create_app(settings: ControllerSettings | None = None) -> FastAPI:
    settings = settings or ControllerSettings()

    init_engine(settings.database_url, settings.db_schema)
    security.configure(settings)
    audit.configure(settings.effective_audit_key())
    directives.configure(settings.redis_url)

    # Warn on any launch path (uvicorn/gunicorn CLI included). The binding-aware
    # fail-closed check lives in controller.main for the `pdci-controller` path.
    if settings.auth_token == security.DEFAULT_DEV_TOKEN:
        log.warning(
            "Using the built-in DEV auth token - set PDCI_AUTH_TOKEN before "
            "exposing PDCI on a network."
        )

    loops = BackgroundLoops(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Run the placement + reaper loops only where enabled. With multiple
        # controller processes (uvicorn --workers N), run them in exactly one to
        # avoid racing schedulers; set PDCI_RUN_SCHEDULER=false in the others.
        if settings.run_scheduler:
            loops.start()
        else:
            log.info("scheduler/reaper disabled in this process (PDCI_RUN_SCHEDULER=false)")
        try:
            yield
        finally:
            if settings.run_scheduler:
                loops.stop()

    app = FastAPI(
        title="PDCI Controller",
        version="0.1.0",
        description="Personal Distributed Computing Infrastructure - control plane",
        lifespan=lifespan,
    )

    # Inject settings into the API module's dependency.
    app.dependency_overrides[api.get_settings] = lambda: settings
    app.include_router(api.router)

    @app.get("/healthz", tags=["meta"])
    def healthz():
        return {
            "status": "ok",
            "version": "0.1.0",
            "scheduler": settings.run_scheduler,
            "directives_backend": "redis" if directives.redis_enabled() else "memory",
            "login_enabled": settings.login_enabled(),
        }

    # Dashboard (blueprint: simple dashboard in Phase 1).
    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

        @app.get("/", include_in_schema=False)
        def dashboard():
            index = STATIC_DIR / "index.html"
            if index.exists():
                return FileResponse(str(index))
            return {"message": "PDCI controller running. See /docs."}

    return app
