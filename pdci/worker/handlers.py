"""Typed task handlers (the Python runtime).

A handler is a plain function ``(payload: dict) -> dict``. Workers advertise the
handler names they support as their capabilities, and the controller only
schedules a task to a worker that has the matching handler. There is no
arbitrary-code or shell path - this is the "authenticated, typed jobs" model
from the blueprint's security section.

Add your own handlers with the ``@handler`` decorator.
"""

from __future__ import annotations

import math
import os
import platform
import time
from collections.abc import Callable

HandlerFn = Callable[[dict], dict]

_REGISTRY: dict[str, HandlerFn] = {}


def handler(name: str) -> Callable[[HandlerFn], HandlerFn]:
    def deco(fn: HandlerFn) -> HandlerFn:
        _REGISTRY[name] = fn
        return fn

    return deco


def get_handler(name: str) -> HandlerFn | None:
    return _REGISTRY.get(name)


def registered_handlers() -> list[str]:
    return sorted(_REGISTRY)


def run_task(task_type: str, payload: dict) -> dict:
    """Entry point executed inside the worker process pool.

    Top-level (module scope) so ``ProcessPoolExecutor`` can pickle it on
    Windows (spawn start method). Re-imports populate ``_REGISTRY`` in the child.
    """
    fn = get_handler(task_type)
    if fn is None:
        raise RuntimeError(f"no registered handler for task type '{task_type}'")
    result = fn(payload or {})
    if not isinstance(result, dict):
        return {"value": result}
    return result


# --------------------------------------------------------------------------- #
# Built-in handlers
# --------------------------------------------------------------------------- #
@handler("echo")
def _echo(payload: dict) -> dict:
    return {"echo": payload, "host": platform.node()}


@handler("sleep")
def _sleep(payload: dict) -> dict:
    """Sleep for payload['seconds']; handy for scheduling/recovery demos."""
    seconds = float(payload.get("seconds", 1.0))
    time.sleep(seconds)
    return {"slept_s": seconds, "host": platform.node()}


@handler("prime_count")
def _prime_count(payload: dict) -> dict:
    """CPU-bound: count primes <= n. Deterministic work for speedup benchmarks."""
    n = int(payload.get("n", 100_000))
    if n < 2:
        return {"n": n, "primes": 0}
    sieve = bytearray([1]) * (n + 1)
    sieve[0] = sieve[1] = 0
    for i in range(2, int(math.isqrt(n)) + 1):
        if sieve[i]:
            sieve[i * i :: i] = bytearray(len(sieve[i * i :: i]))
    count = sum(sieve)
    return {"n": n, "primes": count, "host": platform.node()}


def _data_dir() -> str:
    """The worker's filesystem sandbox root (shared via env to pool children)."""
    return os.path.realpath(os.environ.get("PDCI_WORKER_DATA_DIR", "./pdci_data"))


def resolve_in_sandbox(path: str) -> str:
    """Resolve ``path`` and confine it to the worker data dir.

    Relative paths are taken relative to the data dir. Absolute paths and any
    ``..`` traversal are allowed only if they still resolve inside the sandbox.
    Raises ``PermissionError`` otherwise. This enforces the blueprint's
    "restrict each job's filesystem access" rule so a task cannot read arbitrary
    files on the owner's machine.
    """
    base = _data_dir()
    candidate = path if os.path.isabs(path) else os.path.join(base, path)
    real = os.path.realpath(candidate)
    if os.path.commonpath([base, real]) != base:
        raise PermissionError(f"path escapes worker sandbox: {path!r}")
    return real


@handler("pdf_metadata")
def _pdf_metadata(payload: dict) -> dict:
    """Extract basic metadata/page count from a PDF (blueprint PoC workload).

    The path is confined to the worker's data dir. Requires pypdf; degrades to a
    clear error if it is not installed so the rest of the system still runs.
    """
    path = payload.get("path")
    if not path:
        raise ValueError("pdf_metadata requires 'path'")
    path = resolve_in_sandbox(str(path))
    try:
        from pypdf import PdfReader
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("pypdf not installed; `pip install pypdf`") from exc

    reader = PdfReader(path)
    meta = reader.metadata or {}
    return {
        "path": path,
        "pages": len(reader.pages),
        "title": str(meta.get("/Title", "")) if meta else "",
        "author": str(meta.get("/Author", "")) if meta else "",
        "host": platform.node(),
    }
