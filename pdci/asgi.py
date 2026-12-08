"""ASGI entrypoint for running the controller under an external server.

Use this with the uvicorn or gunicorn CLI:

    uvicorn pdci.asgi:app --host 0.0.0.0 --port 8080
    gunicorn pdci.asgi:app -k uvicorn.workers.UvicornWorker -w 1 -b 0.0.0.0:8080

IMPORTANT: run a SINGLE worker process (uvicorn default, or `-w 1` for gunicorn).
The scheduler and stale-worker reaper run in-process; multiple server workers
would each start their own scheduler and double-schedule tasks. For more HTTP
capacity, put a reverse proxy in front rather than raising the worker count.

Configuration is read from environment variables / `.env` (see pdci.config).
Binding (host/port/TLS) is controlled by the server CLI here, not by PDCI_HOST;
so when you launch this way, set a strong PDCI_AUTH_TOKEN yourself — the
fail-closed bind check only runs via `pdci-controller` / `python -m
pdci.controller.main`.
"""

from __future__ import annotations

from .controller.app import create_app

app = create_app()
